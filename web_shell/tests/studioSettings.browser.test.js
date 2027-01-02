import { installRenewal, renew } from './studioRenewalFixture.js';
import assert from 'node:assert/strict';
import { chooseOpenAIForStart } from './studioModelChoiceFixture.js';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);
const pages = path.join(root, 'factory_app/app/admin/pages');
const selection = { kind: 'subscription', dashboard_app_id: 'first-dashboard', build_registry_id: 'first-registry',
  build_id: 'selected-build', app_bundle_id: 'selected-bundle', artifact_version_id: 'selected-contract' };
const descriptor = { selection, app_id: 'studio-host', artifact_kind: 'subscription_contract', artifact_key: 'customer-plans' };
const billing = { status: 'configured', dashboard_app_id: 'first-dashboard', app_name: 'First app', artifact_version_id: 'selected-bundle',
  settings_refinement: descriptor, products: [{ label: 'Customer plans', default_plan_id: 'starter', plans: [{ plan_id: 'starter', label: 'Starter', price: { amount_cents: 0, currency: 'USD', interval: 'month' } }] }] };

test('app settings reuse exact-build refinement, cancellation, saved resume and staged review', async t => {
  const bundle = await build({
    stdin: { contents: `import React from 'react';import {createRoot} from 'react-dom/client';import {BrowserRouter,Routes,Route} from 'react-router-dom';
      import Billing from ${JSON.stringify(path.join(pages, 'AppBillingPage.jsx'))};
      import Branding from ${JSON.stringify(path.join(pages, 'AppBrandingPage.jsx'))};
      import AppIntegrations from ${JSON.stringify(path.join(pages, 'AppIntegrationsPage.jsx'))};
      import WorkspaceIntegrations from ${JSON.stringify(path.join(pages, 'WorkspaceIntegrationsPage.jsx'))};
      import { FixtureSession } from '@mozaiks/chat-ui/context/ChatUIContext';
      createRoot(document.getElementById('root')).render(<FixtureSession><BrowserRouter><Routes>
        <Route path="/apps/:appId/integrations" element={<AppIntegrations/>}/>
        <Route path="/integrations" element={<WorkspaceIntegrations/>}/>
        <Route path="/apps/:appId/billing" element={<Billing/>}/><Route path="/apps/:appId/branding" element={<Branding/>}/><Route path="/chat" element={<h1>Saved workflow session</h1>}/></Routes></BrowserRouter></FixtureSession>);`, resolveDir: shell, loader: 'jsx' },
    define: { 'process.env': '{}', 'process.env.NODE_ENV': '"test"', 'import.meta.env': '{}' },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx', '.png': 'dataurl' },
    nodePaths: [path.join(shell, 'node_modules')], alias: {
      react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom'),
      'react-router-dom': path.join(shell, 'node_modules/react-router-dom'), 'react-icons': path.join(shell, 'node_modules/react-icons'),
      '@mozaiks/chat-ui/ui': path.join(root, 'chat-ui/src/ui/index.js'),
      '@mozaiks/chat-ui/hooks/useWorkflowStart.js': path.join(root, 'chat-ui/src/hooks/useWorkflowStart.js'),
      '@mozaiks/chat-ui/navigation/shellRoutes.js': path.join(root, 'chat-ui/src/navigation/shellRoutes.js'),
    },
    plugins: [{ name: 'host-context', setup(builder) {
      builder.onResolve({ filter: /^@mozaiks\/chat-ui\/workspace$|ChatUIContext$|NavigationProvider$/ }, args => ({ path: args.path.endsWith('workspace') ? 'workspace' : 'context', namespace: 'fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, args => ({ contents: args.path === 'context'
        ? `import React,{createContext,useContext,useState} from 'react';import {flushSync} from 'react-dom';
          import { renewableSession } from './tests/studioRenewalFixture.js';
          const login=window.testRenewal && await renewableSession((user,token)=>window.fixtureReplaceSession(user,token,true));
          const fallback={getAccessToken:()=>window.fixtureToken};
          window.mozaiksAuth=login?.adapter || fallback;
          const Context=createContext(null);export const NavigationContext=createContext(null);
          const config={appId:'studio-host',auth:{required:true,runtime:{enabled:true,provider:'oidc',local_development:false},
            frontend:{authority:'https://config.example.test',discovery_url:'https://config.example.test/discovery',client_id:'fixture-client'}}};
          export function FixtureSession({children}) {
            const [session,setSession]=useState(()=>({user:login?.initialUser||window.fixtureInitialSession?.user||{id:'owner',app_id:'studio-host'},revision:0}));
            const [navigationAuth,setNavigationAuth]=useState(()=>({...config.auth,frontend:{...config.auth.frontend,authority:'https://navigation.example.test'}}));
            if(!window.fixtureOriginalFetch) {
              window.fixtureToken=window.fixtureInitialSession?.token||'fixture-token';window.fixturePending=0;window.fixtureJsonGates={};window.fixtureOriginalFetch=window.fetch.bind(window);
              window.fetch=async(input,options={})=>{
                const tracked=String(input).startsWith('/api/');const capturedToken=window.fixtureToken;if(tracked)window.fixturePending++;
                const request=tracked&&window.fixtureIgnoreAbort?{...options,signal:undefined}:options;
                try {const response=await window.fixtureOriginalFetch(input,request);
                  if(tracked){const json=response.json.bind(response);response.json=async(...args)=>{
                    try{const value=await json(...args);const gate=window.fixtureJsonGates[capturedToken];
                      if(gate){gate.parsed=true;await new Promise(resolve=>{gate.release=resolve})}return value;
                    }finally{window.fixturePending--}}}
                  return response;
                }catch(error){if(tracked)window.fixturePending--;throw error}
              };
            }
            window.fixtureHoldJson=token=>{window.fixtureJsonGates[token]={parsed:false,release:null}};
            window.fixtureReleaseJson=token=>{window.fixtureJsonGates[token].release();delete window.fixtureJsonGates[token]};
            window.fixtureUser=session.user;
            window.fixtureReplaceSession=(user,token,renewal=false)=>{
              if(!renewal)window.mozaiksAuth=fallback;
              window.fixtureToken=token;flushSync(()=>setSession(current=>({user,revision:current.revision+1})))};
            window.fixtureMutateSession=(patch,token)=>{window.fixtureToken=token;Object.assign(session.user,patch);flushSync(()=>setSession(current=>({...current,revision:current.revision+1})))};
            window.fixtureNavigationAuth=navigationAuth;window.fixtureConfigAuth=config.auth;
            window.fixtureSetNavigationAuth=(auth,token)=>{window.fixtureToken=token;flushSync(()=>setNavigationAuth(auth))};
            window.fixtureSetConfigAuth=auth=>{config.auth=auth;flushSync(()=>setSession(current=>({...current,revision:current.revision+1})))};
            const hostPages=JSON.parse(localStorage.getItem('fixtureHostPages')||'null')||undefined;
            return React.createElement(NavigationContext.Provider,{value:{navigation:{auth:navigationAuth},pages:hostPages}},
              React.createElement(Context.Provider,{value:{user:session.user,config,loading:false,auth:window.mozaiksAuth}},children));
          }
          export const useChatUI=()=>useContext(Context);`
        : 'export const WorkspaceLayout=({children})=>children;', resolveDir: shell }));
    } }],
  });
  const stylesheet = path.join(shell, 'styles.css');
  const styles = await postcss([tailwindcss()]).process((await fs.readFile(stylesheet, 'utf8'))
    + '\n@source "' + pages.replaceAll('\\', '/') + '";\n@source "' + path.join(root, 'chat-ui/src/ui').replaceAll('\\', '/') + '";', { from: stylesheet });
  let payload = billing;
  let pending = null;
  let cancellation = 'normal';
  const sessionReads = [];
  const sessionState = () => ({ session_id:'session-a', app_id:'studio-host', user_id:'owner', target_app_id:'target-a',
    lifecycle_state:pending ? 'awaiting_decision' : 'active', pending_harness_decision:pending,
    active_revision_id:'revision-one', active_change_request_id:'change-one' });
  let outcome = 'proposal';
  let returnMode = 'valid';
  let returnedPayload = billing;
  const settingsReads = [];
  const posts = [];
  const auth = [];
  let identityMode = false;
  const identityFixtures = new Map();
  const identityRequests = [];
  const unexpectedIdentityRequests = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost');
    if (url.pathname.startsWith('/api/')) {
      auth.push(req.headers.authorization);
      res.setHeader('Content-Type', 'application/json');
      if (identityMode) {
        const fixture = identityFixtures.get(req.headers.authorization);
        identityRequests.push({ method: req.method, path: url.pathname, authorization: req.headers.authorization });
        if (!fixture) { res.statusCode = 401;res.end(JSON.stringify({ detail: 'Unknown fixture identity' }));return; }
        if (req.method === 'GET' && url.pathname === '/api/studio/apps/first-dashboard/' + fixture.kind) {
          const send = () => { fixture.settingsResponses++;res.end(JSON.stringify(fixture.payload)); };
          if (fixture.holdGet) fixture.getWaiters.push(send);else send();return;
        }
        if (req.method === 'GET' && url.pathname === '/api/session/state') { res.end(JSON.stringify({ session_state: {} }));return; }
        if (req.method === 'POST' && url.pathname === '/api/studio/apps/first-dashboard/refinement/return-to-saved') {
          let text = '';for await (const chunk of req) text += chunk;
          const body = JSON.parse(text);
          fixture.returnWaiters.push(() => res.end(JSON.stringify({ status: 'returned', chat_id: body.chat_id, dashboard_app_id: 'first-dashboard' })));return;
        }
        unexpectedIdentityRequests.push({ method: req.method, path: url.pathname });
        res.statusCode = 400;res.end(JSON.stringify({ detail: 'Unexpected fixture operation' }));return;
      }
      if (req.method === 'POST') {
        let text = '';for await (const chunk of req) text += chunk;
        const body = JSON.parse(text);posts.push({ path: url.pathname, body });
        if (url.pathname.endsWith('/refinement/return-to-saved')) {
          if (returnMode === 'stale') { res.statusCode = 409;res.end(JSON.stringify({ detail: 'The selected build changed. Reload these settings before continuing.' }));return; }
          if (returnMode === 'cross-app') { res.end(JSON.stringify({ status: 'returned', chat_id: body.chat_id, dashboard_app_id: 'other-dashboard' }));return; }
          payload = returnedPayload;
          res.end(JSON.stringify({ status: 'returned', chat_id: body.chat_id, dashboard_app_id: 'first-dashboard' }));return;
        }
        if (url.pathname.endsWith('/refinement/pause')) { res.end(JSON.stringify({ status: 'paused', chat_id: body.chat_id }));return; }
        if (url.pathname.endsWith('/decisions/resolve')) {
          if (cancellation === 'denied') { res.statusCode = 403; res.end('{}'); return; }
          pending = null;
          const receipt = { ...sessionState(), accepted:false };
          if (cancellation === 'lost') { res.statusCode = 503; res.end('{}'); return; }
          if (cancellation === 'replaced') pending = { decision_id:'replacement' };
          if (cancellation === 'other-target') receipt.target_app_id = 'target-b';
          if (cancellation === 'accepted') receipt.accepted = true;
          res.end(JSON.stringify({session_state:receipt}));return;
        }
        if (outcome === 'stale') { res.statusCode = 409;res.end(JSON.stringify({ detail: 'The selected build changed. Refresh settings before editing.' }));return; }
        if (outcome === 'staged') { res.end(JSON.stringify({ execution_mode: 'coding_worker', coding_worker: { status: 'validated', metadata: { build_record_id: 'candidate' } } }));return; }
        if (body.trigger_payload.harness_action) { pending = null;res.end(JSON.stringify({ execution_mode: 'workflow', chat_id: 'saved-edit', workflow_id: 'SubscriptionContractDesigner' }));return; }
        pending = { trigger_source:'refinement', decision_id: 'change-one', change_request_id: 'change-one', revision_id: 'revision-one', decision_type: 'workflow_reentry',
          message: 'Review the proposed customer-plan edit.', rationale: 'Only the selected contract and dependent artifacts refresh.',
          metadata: { settings_selection: body.settings_selection }, trigger_payload: body.trigger_payload,
          actions: [{ action_id: 'confirm_recommended_workflow', label: 'Continue edit', action_type: 'run_workflow' }] };
        res.end(JSON.stringify({ execution_mode:'harness_decision',harness_decision:pending,
          build_registry_id:selection.build_registry_id,change_request_id:pending.change_request_id,
          revision_id:outcome === 'concurrent' ? 'other-revision' : pending.revision_id }));return;
      }
      if (url.pathname === '/api/session/state') {
        sessionReads.push(url.search);
        res.end(JSON.stringify({ session_state:sessionState() }));return;
      }
      settingsReads.push(url.pathname);res.end(JSON.stringify(payload));return;
    }
    res.setHeader('Content-Type', url.pathname === '/fixture.js' ? 'text/javascript' : 'text/html');
    res.end(url.pathname === '/fixture.js' ? bundle.outputFiles[0].text : '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><style>' + styles.css + '</style><div id="root"></div><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections();server.close(resolve); }));
  const browser = await chromium.launch();t.after(() => browser.close());
  const origin = 'http://127.0.0.1:' + server.address().port;
  for (const width of [390, 1280]) await t.test(width + 'px', async () => {
    payload = billing;pending = null;outcome = 'proposal';returnMode = 'valid';returnedPayload = billing;posts.length = 0;settingsReads.length = 0;
    const page = await browser.newPage({ viewport: { width, height: 844 } });page.setDefaultTimeout(5000);
    const errors = [];page.on('pageerror', error => errors.push(error.message));
    try {
      await page.goto(origin + '/apps/first-dashboard/billing');
      await expect(page.getByRole('heading', { name: 'Customer plans', exact: true, level: 1 })).toBeVisible();
      await expect(page.getByText('Plans in selected build', { exact: true })).toBeVisible();
      await expect(page.getByText('$0.00 / month', { exact: true })).toBeVisible();
      await page.getByRole('button', { name: 'Edit subscription', exact: true }).click();
      await page.getByRole('textbox').fill('Change the customer plan.');
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (process.env.STUDIO_SETTINGS_EVIDENCE_DIR) {
        await fs.mkdir(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, { recursive: true });
        await page.screenshot({ path: path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, 'subscription-' + width + '.png'), fullPage: true });
      }
      await page.getByRole('button', { name: 'Cancel', exact: true }).click();
      assert.equal(posts.length, 0);
      await expect(page).toHaveURL(/first-dashboard\/billing$/);
      await page.getByRole('button', { name: 'Edit subscription', exact: true }).click();
      await page.getByRole('textbox').fill('Change the customer plan.');
      await chooseOpenAIForStart(page, page.getByRole('button', { name: 'Prepare edit', exact: true }));
      await expect(page.getByText('Review the proposed customer-plan edit.', { exact: true })).toBeVisible();
      assert.deepEqual(posts[0].body.settings_selection, selection);
      assert.equal(posts[0].body.app_id, 'studio-host');
      assert.equal(posts[0].body.build_registry_id, 'first-registry');
      assert.equal(posts[0].body.trigger_payload.refinement_request.artifact_version_id, 'selected-contract');
      assert.equal(posts[0].body.workflow_id, undefined);
      await page.reload();
      await expect(page.getByRole('button', { name: 'Cancel edit', exact: true })).toBeVisible();
      const readsBeforeCancel = sessionReads.length;
      await page.getByRole('button', { name: 'Cancel edit', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Edit subscription', exact: true })).toBeEnabled();
      assert.deepEqual(sessionReads.slice(readsBeforeCancel), ['?build_registry_id=first-registry']);
      assert.deepEqual(posts.at(-1), { path: '/api/session/decisions/resolve', body: { decision_id: 'change-one', accepted: false, build_registry_id: 'first-registry' } });
      await expect(page).toHaveURL(/first-dashboard\/billing$/);
      await page.getByRole('button', { name: 'Edit subscription', exact: true }).click();
      await page.getByRole('textbox').fill('Change the customer plan.');
      await page.getByRole('button', { name: 'Prepare edit', exact: true }).click();
      await page.getByRole('button', { name: 'Continue edit', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Saved workflow session' })).toBeVisible();
      const query = new URL(page.url()).searchParams;
      assert.equal(query.get('workflow'), 'SubscriptionContractDesigner');assert.equal(query.get('chat_id'), 'saved-edit');assert.equal(query.get('app_id'), 'studio-host');
      const beforeSavedSession = posts.length;
      for (const [surface, kind, workflow] of [
        ['billing', 'subscription', 'SubscriptionContractDesigner'], ['branding', 'branding', 'ThemeCapture'],
      ]) {
        for (const capability of [false, undefined, 1, 'true']) {
          const resume = { chat_id: 'registered-' + kind, workflow_id: workflow, app_id: 'studio-host',
            kind, status: 'in_progress', can_return: false };
          if (capability !== undefined) resume.can_pause = capability;
          payload = { status: 'edit_in_progress', dashboard_app_id: 'first-dashboard', app_name: 'First app', resume };
          await page.goto(origin + '/apps/first-dashboard/' + surface);
          await expect(page.getByText('An edit is saved for this app. Resume its session to continue.', { exact: true })).toBeVisible();
          await expect(page.getByRole('button', { name: 'Pause edit', exact: true })).toHaveCount(0);
          await expect(page.getByRole('link', { name: 'Resume edit', exact: true })).toBeVisible();
          await page.getByRole('link', { name: 'Resume edit', exact: true }).click();
          await expect(page.getByRole('heading', { name: 'Saved workflow session' })).toBeVisible();
          const savedQuery = new URL(page.url()).searchParams;
          assert.equal(savedQuery.get('workflow'), workflow);
          assert.equal(savedQuery.get('chat_id'), 'registered-' + kind);
          assert.equal(savedQuery.get('app_id'), 'studio-host');
          assert.equal(posts.length, beforeSavedSession);
        }
      }
      const beforeResume = posts.length;
      payload = { status: 'edit_in_progress', dashboard_app_id: 'first-dashboard', app_name: 'First app', resume: { chat_id: 'saved-edit', workflow_id: 'SubscriptionContractDesigner', app_id: 'studio-host', kind: 'subscription', status: 'in_progress', can_return: false, can_pause: true } };
      await page.goto(origin + '/apps/first-dashboard/billing');
      await page.getByRole('button', { name: 'Pause edit', exact: true }).click();
      await expect(page.getByText('Edit paused. Resume its saved session when ready.', { exact: true })).toBeVisible();
      assert.deepEqual(posts.at(-1), { path: '/api/studio/apps/first-dashboard/refinement/pause', body: { chat_id: 'saved-edit', kind: 'subscription' } });
      await expect(page).toHaveURL(/first-dashboard\/billing$/);
      await page.getByRole('link', { name: 'Resume edit', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Saved workflow session' })).toBeVisible();assert.equal(posts.length, beforeResume + 1);
      const failedSession = { chat_id: 'failed-settings-edit', workflow_id: 'SubscriptionContractDesigner', app_id: 'studio-host', kind: 'subscription', status: 'failed', can_return: true };
      payload = { status: 'edit_completed', dashboard_app_id: 'first-dashboard', app_name: 'First app', resume: { ...failedSession, status: 'completed', can_return: false } };
      await page.goto(origin + '/apps/first-dashboard/billing');
      await expect(page.getByText('This edit finished. Review its saved build before accepting the result.', { exact: true })).toBeVisible();
      for (const name of ['Resume edit', 'Pause edit', 'Return to saved settings']) await expect(page.getByRole(name === 'Resume edit' ? 'link' : 'button', { name, exact: true })).toHaveCount(0);
      await expect(page.getByRole('link', { name: 'Review saved builds', exact: true })).toHaveAttribute('href', '/apps/first-dashboard/activity');
      payload = { ...payload, status: 'edit_failed', resume: { ...failedSession, can_return: false } };
      await page.reload();
      await expect(page.getByRole('button', { name: 'Return to saved settings', exact: true })).toHaveCount(0);
      payload = { ...payload, resume: failedSession };
      await page.reload();
      await expect(page.getByRole('button', { name: 'Return to saved settings', exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Resume edit', exact: true })).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Pause edit', exact: true })).toHaveCount(0);
      const returnPostStart = posts.length;
      const beforeReturnReads = settingsReads.length;
      returnMode = 'stale';
      await page.getByRole('button', { name: 'Return to saved settings', exact: true }).click();
      await expect(page.getByRole('alert')).toHaveText('The selected build changed. Reload these settings before continuing.');
      assert.equal(settingsReads.length, beforeReturnReads);
      returnMode = 'cross-app';
      await page.getByRole('button', { name: 'Return to saved settings', exact: true }).click();
      await expect(page.getByRole('alert')).toHaveText('The edit state could not be confirmed. Reload these settings.');
      assert.equal(settingsReads.length, beforeReturnReads);
      assert.ok(!(await page.locator('body').innerText()).includes('other-dashboard'));
      returnMode = 'valid';returnedPayload = billing;
      await page.getByRole('button', { name: 'Return to saved settings', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Edit subscription', exact: true })).toBeVisible();
      await expect(page).toHaveURL(/first-dashboard\/billing$/);
      await expect(page.getByText('Plans in selected build', { exact: true })).toBeVisible();
      assert.equal(settingsReads.length, beforeReturnReads + 1);
      assert.equal(posts.length, returnPostStart + 3);
      for (const post of posts.slice(returnPostStart)) assert.deepEqual(post, { path: '/api/studio/apps/first-dashboard/refinement/return-to-saved', body: { chat_id: 'failed-settings-edit', kind: 'subscription' } });
      payload = billing;outcome = 'stale';
      await page.goto(origin + '/apps/first-dashboard/billing');
      await page.getByRole('button', { name: 'Edit subscription', exact: true }).click();
      await page.getByRole('textbox').fill('Update the price.');await page.getByRole('button', { name: 'Prepare edit', exact: true }).click();
      await expect(page.getByText('The selected build changed. Refresh settings before editing.', { exact: true })).toBeVisible();
      await expect(page).toHaveURL(/first-dashboard\/billing$/);
      payload = { ...billing, settings_refinement: undefined };
      await page.reload();await expect(page.getByRole('heading', { name: 'Customer plans', exact: true, level: 1 })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Edit subscription', exact: true })).toHaveCount(0);
      payload = { status: 'configured', dashboard_app_id: 'first-dashboard', app_name: 'First app', theme: { theme: { primary: '#123456', font: 'Inter' } }, settings_refinement: { ...descriptor, artifact_kind: 'app_bundle', artifact_key: 'app_bundle', selection: { ...selection, kind: 'branding', artifact_version_id: 'selected-bundle' } } };
      pending = { decision_id: 'subscription-pending', metadata: { settings_selection: selection } };
      await page.goto(origin + '/apps/first-dashboard/branding');
      await expect(page.getByRole('link', { name: 'Open pending edit', exact: true })).toHaveAttribute('href', '/apps/first-dashboard/billing');
      // A host that routes the app's subscription plans elsewhere is followed there.
      await page.evaluate(() => localStorage.setItem('fixtureHostPages', JSON.stringify([
        { path: '/apps/:appId/billing', component: 'HostBillingPage' },
        { path: '/apps/:appId/subscriptions', component: 'AppBillingPage' },
      ])));
      await page.goto(origin + '/apps/first-dashboard/branding');
      await expect(page.getByRole('link', { name: 'Open pending edit', exact: true })).toHaveAttribute('href', '/apps/first-dashboard/subscriptions');
      await page.evaluate(() => localStorage.removeItem('fixtureHostPages'));
      await expect(page.getByRole('button', { name: 'Cancel edit', exact: true })).toHaveCount(0);
      await expect(page.getByRole('button', { name: /^(Edit theme|Design a logo)$/ })).toHaveCount(0);
      pending = null;outcome = 'staged';
      await page.reload();
      await expect(page.getByText('#123456', { exact: true })).toBeVisible();
      await expect(page.getByText('Initials stand in for a logo.', { exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Open Project' })).toHaveCount(0);
      const theme = page.getByRole('button', { name: 'Edit theme', exact: true });
      const logo = page.getByRole('button', { name: 'Design a logo', exact: true });
      await expect(theme).toBeInViewport();
      await expect(logo).toBeInViewport();
      const beforeBrandEdit = posts.length;
      await logo.click();
      const logoRequest = page.getByRole('textbox', { name: 'Design a logo' });
      await expect(logoRequest).toHaveValue('');
      await expect(page.getByRole('button', { name: 'Prepare edit' })).toBeDisabled();
      await logoRequest.fill('A leaf inside a green circle');
      await page.route('**/api/workflows/trigger', route => route.fulfill({ status: 422, json: { detail: {
        code: 'studio_model_choice_required', message: 'Choose an available model.',
        models: [{ id: 'openai', label: 'OpenAI' }],
      } } }), { times: 1 });
      await page.getByRole('button', { name: 'Prepare edit' }).click();
      const modelPrompt = page.getByText('Choose an available model.', { exact: true });
      const modelPicker = page.getByRole('combobox', { name: 'AI model' });
      await expect(modelPrompt).toBeVisible();
      await expect(modelPicker).toBeVisible();
      await page.getByRole('button', { name: 'Cancel', exact: true }).click();
      await theme.click();
      const themeRequest = page.getByRole('textbox', { name: 'Edit theme' });
      await expect(themeRequest).toHaveValue('');
      await expect(modelPrompt).toHaveCount(0);
      await expect(modelPicker).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Prepare edit' })).toBeDisabled();
      await themeRequest.fill('Use a darker primary color.');
      assert.equal(posts.length, beforeBrandEdit);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await chooseOpenAIForStart(page, page.getByRole('button', { name: 'Prepare edit', exact: true }));
      await expect(page.getByRole('link', { name: 'Review saved builds', exact: true })).toHaveAttribute('href', '/apps/first-dashboard/activity');
      assert.equal(posts.length, beforeBrandEdit + 1);
      assert.equal(posts.at(-1).body.settings_selection.artifact_version_id, 'selected-bundle');
      assert.equal(posts.at(-1).body.trigger_payload.refinement_request.raw_user_request, 'Use a darker primary color.');
      await page.reload();
      await logo.click();
      await logoRequest.fill('A leaf inside a green circle');
      await chooseOpenAIForStart(page, page.getByRole('button', { name: 'Prepare edit' }));
      await expect(page.getByRole('link', { name: 'Review saved builds' })).toBeVisible();
      assert.equal(posts.length, beforeBrandEdit + 2);
      const { settings_selection, trigger_payload } = posts.at(-1).body;
      assert.deepEqual(settings_selection, payload.settings_refinement.selection);
      assert.equal(trigger_payload.refinement_request.raw_user_request, 'Design a logo for my app. A leaf inside a green circle');
      assert.equal(trigger_payload.refinement_request.source_surface, 'branding_settings');
      assert.ok(posts.every(post => !/accept|promote|publish|activate/.test(post.path)));
      const savedBranding = payload;
      payload = { status: 'edit_failed', dashboard_app_id: 'first-dashboard', app_name: 'First app', resume: { ...failedSession, workflow_id: 'ThemeCapture', kind: 'branding' } };
      await page.reload();
      await expect(page.getByRole('button', { name: 'Return to saved settings', exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Resume edit', exact: true })).toHaveCount(0);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (process.env.STUDIO_SETTINGS_EVIDENCE_DIR) await page.screenshot({ path: path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, 'failed-settings-' + width + '.png'), fullPage: true });
      const beforeBrandReturn = posts.length;
      returnedPayload = savedBranding;
      await page.getByRole('button', { name: 'Return to saved settings', exact: true }).click();
      await expect(theme).toBeVisible();
      await expect(logo).toBeVisible();
      await expect(page.getByText('#123456', { exact: true })).toBeVisible();
      await expect(page).toHaveURL(/first-dashboard\/branding$/);
      assert.equal(posts.length, beforeBrandReturn + 1);
      assert.deepEqual(posts.at(-1), { path: '/api/studio/apps/first-dashboard/refinement/return-to-saved', body: { chat_id: 'failed-settings-edit', kind: 'branding' } });
      if (process.env.STUDIO_SETTINGS_EVIDENCE_DIR) await page.screenshot({ path: path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, 'returned-branding-' + width + '.png'), fullPage: true });
      payload = { ...payload, settings_refinement: undefined, settings_refinement_unavailable: 'The selected build is unavailable. Return to Project to review it.' };
      await page.reload();
      await expect(page.getByText(payload.settings_refinement_unavailable, { exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Open Project' })).toHaveAttribute('href', '/apps/first-dashboard/building');
      await expect(page.getByRole('button', { name: /^(Edit theme|Design a logo)$/ })).toHaveCount(0);
      assert.deepEqual(errors, []);
    } catch (error) { throw new Error(error.message + "\nBrowser errors: " + JSON.stringify(errors) + "\nPage: " + (await page.locator('body').innerText())); } finally { await page.close(); }
  });
  for (const width of [390, 1280]) await t.test('Branding preview ' + width + 'px', async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    page.setDefaultTimeout(5000);
    const before = posts.length;
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin === origin) return route.continue();
      errors.push('External resource requested: ' + url.origin);
      return route.abort();
    });
    try {
      const app = { dashboard_app_id: 'first-dashboard', app_name: 'First app' };
      payload = {
        ...app, status: 'no_build',
        theme: {
          theme: { primary: 'cyan', appearance: 'dark', branding: { logo_url: 'https://example.invalid/logo.png' } },
          identity: { app_name: 'First app', tagline: 'Keep notes together' },
          colors: { primary: { main: '#24b5ac' }, secondary: { main: 'url(https://example.invalid/color)' } },
          fonts: { heading: { family: 'Open Sans' }, body: { family: 'Inter' } },
        },
        preview_images: {
          logo: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAAN0lEQVR4nO3QQREAMAgDQYokNKGpdstUBZ+Ngcvsqb4vFpebcQcIECBAgAABAgQIECBAgACBLzAE8wJrmpI3GgAAAABJRU5ErkJggg==',
          banner: 'https://example.invalid/banner.png',
        },
      };
      await page.goto(origin + '/apps/first-dashboard/branding');
      await expect(page.getByText(/Saved Look & feel preview/)).toBeVisible();
      const welcome = page.getByRole('img', { name: 'Illustrative welcome screen for First app', exact: true });
      const project = page.getByRole('link', { name: 'Open Project', exact: true });
      await expect(project).toHaveAttribute('href', '/apps/first-dashboard/building');
      await expect(welcome).toBeVisible();
      await expect(welcome.locator('img')).toHaveAttribute('src', payload.preview_images.logo);
      await expect(welcome.getByText('Get started')).toHaveCSS('background-color', 'rgb(36, 181, 172)');
      await expect(welcome.getByText('First app')).toHaveCSS('font-family', /Open Sans/);
      await expect(welcome.locator('a, button, input')).toHaveCount(0);
      await expect(page.getByRole('heading', { name: 'Brand identity', exact: true })).toBeVisible();
      await expect(page.getByText('Keep notes together')).toBeVisible();
      await expect(page.getByText('#24b5ac', { exact: true })).toBeVisible();
      await expect(page.getByText('Open Sans', { exact: true })).toBeVisible();
      await expect(page.getByText('Inter', { exact: true })).toBeVisible();
      await expect(page.getByRole('img', { name: 'Logo', exact: true })).toBeVisible();
      await expect.poll(() => page.getByRole('img', { name: 'Logo', exact: true }).evaluate(image => image.naturalWidth)).toBe(32);
      await expect(page.getByRole('img', { name: 'Banner', exact: true })).toHaveCount(0);
      await expect(page.getByText(/example\.invalid/)).toHaveCount(0);
      await expect(page.getByRole('button', { name: /^(Edit theme|Design a logo)$/ })).toHaveCount(0);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      // A damaged PNG can have the right signature. Keep the saved palette and use initials.
      payload = { ...payload, preview_images: { logo: 'data:image/png;base64,iVBORw0KGgoA' } };
      await page.reload();
      await expect(page.getByText(/Logo preview unavailable/)).toBeVisible();
      await expect(welcome.getByText('FA', { exact: true })).toBeVisible();
      await expect(welcome.locator('img')).toHaveCount(0);
      await expect(page.getByText('#24b5ac', { exact: true })).toBeVisible();
      payload = { ...app, status: 'no_build' };
      await page.reload();
      await expect(page.getByText('No branding saved yet', { exact: true })).toBeVisible();
      await expect(project).toHaveAttribute('href', '/apps/first-dashboard/building');
      await expect(welcome).toHaveCount(0);
      await expect(page.getByText(/Saved Look & feel preview/)).toHaveCount(0);
      await expect(page.getByText('#24b5ac', { exact: true })).toHaveCount(0);
      await expect(page.getByRole('img', { name: 'Logo', exact: true })).toHaveCount(0);
      await expect(page.getByRole('button', { name: /^(Edit theme|Design a logo)$/ })).toHaveCount(0);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      payload = { ...app, status: 'validation_required' };
      await page.reload();
      await expect(page.getByText('No editable Factory build', { exact: true })).toBeVisible();
      await expect(project).toHaveAttribute('href', '/apps/first-dashboard/building');
      await expect(welcome).toHaveCount(0);
      await expect(page.getByRole('button', { name: /^(Edit theme|Design a logo)$/ })).toHaveCount(0);
      payload = { ...app, dashboard_app_id: 'another-app', status: 'configured', theme: { theme: { primary: '#24b5ac' } } };
      await page.reload();
      await expect(page.getByRole('alert')).toContainText('The branding response does not match this app.');
      await expect(page.getByText('#24b5ac', { exact: true })).toHaveCount(0);
      await expect(project).toHaveCount(0);
      await expect(welcome).toHaveCount(0);
      assert.equal(posts.length, before);
      assert.deepEqual(errors, []);
    } catch (error) { throw new Error(error.message + "\nBrowser errors: " + JSON.stringify(errors) + "\nPage: " + (await page.locator('body').innerText())); } finally { await page.close(); }
  });
  for (const width of [390, 1280]) await t.test('cancel and reconcile only the selected edit at ' + width, async () => {
    payload = billing;
    const page = await browser.newPage({viewport:{width,height:844}});
    const url = origin + '/apps/first-dashboard/billing';
    const proposal = { decision_id:'change-one', revision_id:'revision-one', change_request_id:'change-one',
      message:'Check this edit', trigger_source:'refinement', decision_type:'workflow_reentry',
      metadata:{settings_selection:selection}, actions:[{action_id:'confirm_recommended_workflow',label:'Continue edit'}] };
    try {
      pending=null;outcome='concurrent';posts.length=0;
      await page.goto(url);
      await page.getByRole('button',{name:'Edit subscription',exact:true}).click();
      await page.getByRole('textbox').fill('Check my edit.');
      await chooseOpenAIForStart(page,page.getByRole('button',{name:'Prepare edit',exact:true}));
      await expect(page.getByText(/pending edit changed/)).toBeVisible();
      await expect(page.getByRole('button',{name:/Continue edit|Cancel edit/})).toHaveCount(0);
      assert.equal(posts.length,1);
      outcome='proposal';
      for (const foreign of [{decision_type:'unregistered'}, {revision_id:'stale'}, {trigger_source:'unrelated'},
        {metadata:{settings_selection:{...selection,dashboard_app_id:'another-app'}}}]) {
        pending = {...proposal,...foreign}; posts.length=0;
        await page.goto(url);
        await expect(page.getByText(/pending edit does not match/)).toBeVisible();
        await expect(page.getByRole('button',{name:/Continue edit|Cancel edit/})).toHaveCount(0);
        assert.deepEqual(posts,[]);
      }
      for (const mode of ['lost','accepted','other-target','replaced','denied']) {
        pending = proposal; cancellation = mode; posts.length=0;sessionReads.length=0;
        await page.goto(url);
        await page.getByRole('button',{name:'Cancel edit',exact:true}).evaluate(el=>{el.click();el.click()});
        await expect(page.getByText(/Cancellation could not be confirmed/)).toBeVisible();
        await expect(page.getByRole('button',{name:'Edit subscription',exact:true})).toBeDisabled();
        await expect(page.getByRole('button',{name:/Continue edit|Cancel edit/})).toHaveCount(0);
        assert.deepEqual(sessionReads,Array(mode === 'denied'?1:2).fill('?build_registry_id=first-registry'));
        assert.deepEqual(posts,[{path:'/api/session/decisions/resolve',body:{decision_id:'change-one',accepted:false,build_registry_id:'first-registry'}}]);
        if (mode === 'replaced') assert.equal(pending.decision_id,'replacement');
        await expect(page).toHaveURL(url);
      }
    } finally { cancellation='normal';pending=null;await page.close(); }
  });
  assert.ok(auth.length > 0 && auth.every(value => value === 'Bearer fixture-token'));
  for (const width of [390, 820, 1280]) await t.test(width + 'px theme and logo drafts survive silent renewal', async t => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    t.after(() => page.close());
    page.setDefaultTimeout(5000);
    await installRenewal(page);
    pending = null;
    payload = { status: 'configured', dashboard_app_id: 'first-dashboard', app_name: 'First app',
      theme: { theme: { primary: '#123456' } }, settings_refinement: { ...descriptor, artifact_kind: 'app_bundle',
        artifact_key: 'app_bundle', selection: { ...selection, kind: 'branding', artifact_version_id: 'selected-bundle' } } };
    const before = posts.length;
    await page.goto(origin + '/apps/first-dashboard/branding');
    for (const name of ['Edit theme', 'Design a logo']) {
      await page.getByRole('button', { name, exact: true }).click();
      const input = page.getByRole('textbox', { name });
      await input.fill('Unsent ' + name);
      await renew(page);
      await expect(input).toHaveValue('Unsent ' + name);
      await page.getByRole('button', { name: 'Cancel', exact: true }).click();
    }
    assert.equal(posts.length, before);
  });
  for (const width of [390, 820, 1280]) for (const scope of ['app', 'workspace']) await t.test(width + 'px ' + scope + ' integration editor belongs to its signed-in session', async t => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    t.after(() => page.close());
    page.setDefaultTimeout(5000);
    const app = scope === 'app';
    let removed;
    const calls = [];
    await page.route('**/api/**', async route => {
      const req = route.request();
      const url = new URL(req.url());
      const action = url.pathname.split('/').at(-1);
      const second = req.headers().authorization === 'Bearer second-fixture';
      const name = second ? 'New mail' : 'Original mail';
      calls.push({ action, method: req.method(), second });
      const reply = json => route.fulfill({ json });
      if (action === 'portfolio') return reply({ apps: [] });
      if (action === 'list_integrations') return reply({ integrations: [
        { id: 'mailer', category: 'email', name, status: 'missing', secrets: [{ name: 'MAIL_KEY', present: false }] },
      ] });
      if (action === 'list_workspace_connectors') return reply({ connectors: [] });
      if (action === 'save_workspace_connector') return reply({ success: true, health_check_supported: true });
      if (action === 'connectors') return reply({
        app_id: 'target', credential_storage_available: true, catalog: [],
        connectors: [{ service: 'mail_relay', display_name: name, ready: true, secret_available: true }],
        declarations: second || removed ? [{ service: 'mail_relay', removable: false }] : [
          { service: 'mail_relay', removable: false }, { service: 'Mail Relay', removable: true, optional: true },
        ],
      });
      if (action === 'delete_app_integration_need') {
        removed = req.postDataJSON();
        return reply({ deleted: true });
      }
      if (action === 'mail_relay' && req.method() === 'PATCH') return reply({ success: true });
      return route.fulfill({ status: 400, json: {} });
    });
    await installRenewal(page);
    await page.goto(origin + (app ? '/apps/first-dashboard/integrations' : '/integrations'));
    const open = page.getByRole('button', { name: app ? 'Manage' : 'Connect', exact: true });
    const dialog = page.getByRole('dialog');
    const input = app ? dialog.getByLabel('API key or secret') : dialog.getByPlaceholder('MAIL_KEY');
    await expect(page.getByRole('heading', { name: 'Original mail' })).toBeVisible();
    await open.click();
    if (app) {
      page.once('dialog', prompt => prompt.accept());
      const reloaded = page.waitForResponse('**/connectors?dashboard_app_id=first-dashboard');
      await dialog.getByRole('button', { name: 'Remove requirement for Mail Relay' }).click();
      await reloaded;
      assert.deepEqual(removed, { app_id: 'target', service: 'Mail Relay' });
      await open.click();
      await expect(dialog.getByRole('button', { name: /Remove requirement/ })).toHaveCount(0);
    }
    await input.fill('fixture input');
    await renew(page);
    await expect(input).toHaveValue('fixture input');
    // Hold the already-parsed response so abort alone cannot hide an obsolete follow-up.
    await page.evaluate(() => window.fixtureHoldJson('renewed-1'));
    await dialog.getByRole('button', { name: app ? 'Save integration' : 'Save & connect' }).click();
    await page.waitForFunction(() => window.fixtureJsonGates['renewed-1'].parsed);
    const openAfterSwitch = await page.evaluate(() => {
      window.fixtureReplaceSession({ id: 'another-owner' }, 'second-fixture');
      return Boolean(document.querySelector('[role="dialog"]'));
    });
    assert.equal(openAfterSwitch, false);
    await expect(page.getByRole('heading', { name: 'New mail' })).toBeVisible();
    await page.evaluate(() => window.fixtureReleaseJson('renewed-1'));
    await page.waitForFunction(() => window.fixturePending === 0);
    await open.click();
    await expect(input).toHaveValue('');
    await expect(dialog.getByRole('button', { name: 'Remove requirement' })).toHaveCount(0);
    assert.deepEqual(calls.filter(c => c.second).map(c => c.action).sort(),
      app ? ['connectors'] : ['list_integrations', 'list_workspace_connectors', 'portfolio']);
    assert.equal(calls.filter(c => c.action === (app ? 'mail_relay' : 'save_workspace_connector')).length, 1);
    assert.ok(!calls.some(c => c.action === 'check_workspace_connector_health'));
  });

  // These are controlled trusted-context and API fixtures, not a real authentication service.
  for (const failure of [{ workspace_id: 'second' }, 401, 403]) await t.test('workspace draft clears on ' +
    (failure.workspace_id || failure) + ' at renewal', async t => {
    const page = await browser.newPage({ viewport: { width: 820, height: 900 } });
    t.after(() => page.close());
    page.setDefaultTimeout(5000);
    const unexpected = [];
    await page.route('**/api/**', route => {
      const action = new URL(route.request().url()).pathname.split('/').at(-1);
      if (action === 'portfolio') return route.fulfill({ json: { apps: [] } });
      if (action === 'list_workspace_connectors') return route.fulfill({ json: { connectors: [] } });
      if (action === 'list_integrations') return route.fulfill({ json: { integrations: [
        { id: 'mailer', category: 'email', name: 'Mail', status: 'missing', secrets: [{ name: 'MAIL_KEY', present: false }] },
      ] } });
      unexpected.push(action);
      return route.fulfill({ status: 400, json: {} });
    });
    await installRenewal(page, failure);
    await page.goto(origin + '/integrations');
    const open = page.getByRole('button', { name: 'Connect', exact: true });
    await open.click();
    const input = page.getByPlaceholder('MAIL_KEY');
    await input.fill('Only for the first workspace');
    await renew(page);
    await expect(page.getByRole('dialog')).toHaveCount(0);
    if (failure.workspace_id) {
      assert.equal(await page.evaluate(() => window.fixtureUser.workspace_id), 'second');
      await open.click();
      await expect(input).toHaveValue('');
    }
    assert.deepEqual(unexpected, []);
  });

  for (const width of [390, 1280]) for (const kind of ['billing', 'branding']) await t.test(kind + ' authenticated replacement ' + width + 'px', async () => {
    identityMode = true;identityFixtures.clear();identityRequests.length = 0;unexpectedIdentityRequests.length = 0;
    const page = await browser.newPage({ viewport: { width, height: 844 } });page.setDefaultTimeout(5000);
    const errors = [];page.on('pageerror', error => errors.push(error.message));
    const browserRequests = [];
    for (const event of ['request', 'requestfinished', 'requestfailed']) page.on(event, request => {
      if (request.url().startsWith(origin + '/api/')) browserRequests.push({ event, url: request.url(), method: request.method(), authorization: request.headers().authorization, failure: request.failure()?.errorText });
    });
    const userA = { id: 'viewer-a', app_id: 'studio-host', tenant_id: 'tenant-a', workspace_id: 'workspace-a', roles: ['owner'], scopes: ['read', 'edit'] };
    const userB = { ...userA, id: 'viewer-b', tenant_id: 'tenant-b', workspace_id: 'workspace-b' };
    const marker = label => label + (kind === 'billing' ? ' plan' : ' font');
    function addFixture(name, { holdGet = false, failed = false } = {}) {
      const token = 'fixture-' + kind + '-' + width + '-' + name;
      const label = 'Private ' + name;
      const payload = kind === 'billing'
        ? { ...billing, app_name: label, settings_refinement: undefined, products: [{ ...billing.products[0], plans: [{ ...billing.products[0].plans[0], label: marker(label) }] }] }
        : { status: 'configured', dashboard_app_id: 'first-dashboard', app_name: label, theme: { theme: { primary: '#123456', font: marker(label) } } };
      if (failed) Object.assign(payload, { status: 'edit_failed', resume: { status: 'failed', chat_id: 'failed-' + name,
        workflow_id: kind === 'billing' ? 'SubscriptionContractDesigner' : 'ThemeCapture', app_id: 'studio-host',
        kind: kind === 'billing' ? 'subscription' : 'branding', can_return: true } });
      const fixture = { token, label, kind, payload, holdGet, getWaiters: [], returnWaiters: [], settingsResponses: 0 };
      identityFixtures.set('Bearer ' + token, fixture);return fixture;
    }
    const countReads = fixture => identityRequests.filter(row => row.method === 'GET' && row.path.endsWith('/' + kind) && row.authorization === 'Bearer ' + fixture.token).length;
    const release = waiters => { while (waiters.length) waiters.shift()(); };
    const replaceViewer = (user, fixture) => page.evaluate(({ user, token }) => {
      window.fixtureReplaceSession(user, token);return document.body.innerText;
    }, { user, token: fixture.token });
    try {
      const a = addFixture('viewer-a');
      await page.addInitScript(({ user, token }) => {
        window.fixtureInitialSession = { user, token };
      }, { user: userA, token: a.token });
      await page.goto(origin + '/apps/first-dashboard/' + kind);
      await expect(page.getByText(marker(a.label), { exact: true })).toBeVisible();
      await page.evaluate(() => { window.fixtureIgnoreAbort = true; });
      const b = addFixture('viewer-b', { holdGet: true });
      const immediatelyAfterB = await replaceViewer(userB, b);
      assert.ok(!immediatelyAfterB.includes(a.label));
      await expect.poll(() => b.getWaiters.length).toBe(1);
      assert.equal(countReads(b), 1);
      release(b.getWaiters);
      await expect(page.getByText(marker(b.label), { exact: true })).toBeVisible();

      const delayedA = addFixture('delayed-a', { holdGet: true });
      await replaceViewer(userA, delayedA);
      await expect.poll(() => delayedA.getWaiters.length).toBe(1);
      const previousBStarts = browserRequests.filter(row => row.event === 'request' && row.authorization === 'Bearer ' + b.token).length;
      b.holdGet = true;
      await replaceViewer(userB, b);
      await expect.poll(() => browserRequests.filter(row => row.event === 'request' && row.authorization === 'Bearer ' + b.token).length).toBe(previousBStarts + 1);
      release(delayedA.getWaiters);
      await expect.poll(() => b.getWaiters.length).toBe(1);
      await page.waitForFunction(() => window.fixturePending === 1);
      await expect(page.getByText(marker(delayedA.label), { exact: true })).toHaveCount(0);
      release(b.getWaiters);
      await expect(page.getByText(marker(b.label), { exact: true })).toBeVisible();
      await page.waitForFunction(() => window.fixturePending === 0);
      await expect(page.getByText(marker(delayedA.label), { exact: true })).toHaveCount(0);

      // Drain the actual A HTTP response, then hold only its parsed JSON value until B is visible.
      const lateJsonA = addFixture('late-json-a');
      await page.evaluate(token => window.fixtureHoldJson(token), lateJsonA.token);
      await replaceViewer(userA, lateJsonA);
      await page.waitForFunction(token => window.fixtureJsonGates[token]?.parsed === true, lateJsonA.token);
      await expect.poll(() => browserRequests.filter(row => row.event === 'requestfinished' && row.authorization === 'Bearer ' + lateJsonA.token).length).toBe(1);
      b.holdGet = false;
      await replaceViewer(userB, b);
      await expect(page.getByText(marker(b.label), { exact: true })).toBeVisible();
      const readsBeforeLateJson = countReads(b);
      await page.evaluate(token => window.fixtureReleaseJson(token), lateJsonA.token);
      await page.waitForFunction(() => window.fixturePending === 0);
      await expect(page.getByText(marker(b.label), { exact: true })).toBeVisible();
      await expect(page.getByText(marker(lateJsonA.label), { exact: true })).toHaveCount(0);
      assert.equal(countReads(b), readsBeforeLateJson, 'late A JSON must not repaint or refetch B');
      const lateJsonWitness = { aHttpFinished: true, bVisibleBeforeAJsonRelease: true, aAbsentAfterRelease: true, bReadsUnchanged: true };

      const returning = addFixture('old-return-lifetime', { failed: true });
      await replaceViewer(userB, returning);
      await page.getByRole('button', { name: 'Return to saved settings', exact: true }).click();
      await expect.poll(() => returning.returnWaiters.length).toBe(1);
      const replacement = addFixture('new-same-claims-lifetime');
      const sameClaims = await page.evaluate(({ token }) => {
        const before = window.fixtureUser;const claims = JSON.stringify(before);
        window.fixtureReplaceSession({ ...before }, token);
        return { newObject: before !== window.fixtureUser, sameClaims: claims === JSON.stringify(window.fixtureUser), text: document.body.innerText };
      }, { token: replacement.token });
      assert.ok(sameClaims.newObject && sameClaims.sameClaims);
      assert.ok(!sameClaims.text.includes('Returning to saved settings'));
      await expect(page.getByText(marker(replacement.label), { exact: true })).toBeVisible();
      const replacementReads = countReads(replacement);
      assert.equal(replacementReads, 1);
      release(returning.returnWaiters);
      await page.waitForFunction(() => window.fixturePending === 0);
      assert.equal(countReads(replacement), replacementReads, 'old Return must not refetch under the replacement identity');
      await expect(page.getByText('Returned to the saved settings. The failed edit remains in saved builds.', { exact: true })).toHaveCount(0);
      await expect(page.getByText(marker(replacement.label), { exact: true })).toBeVisible();

      const scoped = addFixture('mutated-scope', { holdGet: true });
      const mutated = await page.evaluate(({ token }) => {
        const before = window.fixtureUser;
        window.fixtureMutateSession({ workspace_id: 'workspace-next', roles: ['member'], scopes: ['read'] }, token);
        return { sameObject: before === window.fixtureUser, text: document.body.innerText };
      }, { token: scoped.token });
      assert.ok(mutated.sameObject);
      assert.ok(!mutated.text.includes(replacement.label));
      await expect.poll(() => scoped.getWaiters.length).toBe(1);
      release(scoped.getWaiters);
      await expect(page.getByText(marker(scoped.label), { exact: true })).toBeVisible();
      await page.waitForFunction(() => window.fixturePending === 0);
      const configOnly = await page.evaluate(() => {
        const before = window.fixtureUser;
        window.fixtureSetConfigAuth({ ...window.fixtureConfigAuth, frontend: { ...window.fixtureConfigAuth.frontend, authority: 'https://ignored-config.example.test' } });
        return { sameUser: before === window.fixtureUser, text: document.body.innerText };
      });
      assert.ok(configOnly.sameUser && configOnly.text.includes(marker(scoped.label)), 'navigation.auth must take precedence over config.auth');
      const authMutations = [];
      let previousLabel = scoped.label;
      for (const field of ['authority', 'discovery_url', 'required', 'local_development']) {
        const authFixture = addFixture('navigation-' + field, { holdGet: true });
        const changed = await page.evaluate(({ field, token }) => {
          const before = window.fixtureUser;const claims = JSON.stringify(before);
          const auth = window.fixtureNavigationAuth;
          const next = { ...auth, runtime: { ...auth.runtime }, frontend: { ...auth.frontend } };
          if (field === 'authority') next.frontend.authority = 'https://next-authority.example.test';
          if (field === 'discovery_url') next.frontend.discovery_url = 'https://next-discovery.example.test/configuration';
          if (field === 'required') next.required = false;
          if (field === 'local_development') next.runtime.local_development = true;
          window.fixtureSetNavigationAuth(next, token);
          return { sameUser: before === window.fixtureUser, sameClaims: claims === JSON.stringify(window.fixtureUser), text: document.body.innerText };
        }, { field, token: authFixture.token });
        assert.ok(changed.sameUser && changed.sameClaims);
        assert.ok(!changed.text.includes(previousLabel), field + ' must clear the previous settings synchronously');
        await expect.poll(() => authFixture.getWaiters.length).toBe(1);
        assert.equal(countReads(authFixture), 1);
        release(authFixture.getWaiters);
        await expect(page.getByText(marker(authFixture.label), { exact: true })).toBeVisible();
        await page.waitForFunction(() => window.fixturePending === 0);
        authMutations.push({ field, sameUser: changed.sameUser, sameClaims: changed.sameClaims, freshBearer: 'Bearer ' + authFixture.token });
        previousLabel = authFixture.label;
      }
      await expect(page).toHaveURL(origin + '/apps/first-dashboard/' + kind);
      assert.deepEqual(unexpectedIdentityRequests, []);
      assert.deepEqual(errors, []);
      assert.ok(identityRequests.every(row => identityFixtures.has(row.authorization)));
      assert.ok(identityRequests.filter(row => row.method === 'POST').every(row => row.path.endsWith('/refinement/return-to-saved')));
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (process.env.STUDIO_SETTINGS_EVIDENCE_DIR) {
        const name = 'session-replacement-' + kind + '-' + width;
        await page.screenshot({ path: path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, name + '.png'), fullPage: true });
        await fs.writeFile(path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, name + '.json'), JSON.stringify({ qualification: 'controlled fixture UI source QA; not real authentication', requests: identityRequests, sameClaims, mutated, configOnly, authMutations, lateJsonWitness }, null, 2));
      }
    } catch (error) {
      if (process.env.STUDIO_SETTINGS_EVIDENCE_DIR) {
        const name = 'session-failure-' + kind + '-' + width;
        const state = await page.evaluate(() => ({ text: document.body.innerText, url: location.href, pending: window.fixturePending,
          user: window.fixtureUser, token: window.fixtureToken, ignoreAbort: window.fixtureIgnoreAbort }));
        const fixtures = [...identityFixtures.values()].map(fixture => ({ label: fixture.label, token: fixture.token,
          holdGet: fixture.holdGet, pendingGets: fixture.getWaiters.length, pendingReturns: fixture.returnWaiters.length, settingsResponses: fixture.settingsResponses }));
        await fs.writeFile(path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, name + '.json'), JSON.stringify({ qualification: 'controlled fixture UI diagnostic, not real authentication', error: error.message, state, requests: identityRequests, browserRequests, fixtures, pageErrors: errors, unexpected: unexpectedIdentityRequests }, null, 2));
        await page.screenshot({ path: path.join(process.env.STUDIO_SETTINGS_EVIDENCE_DIR, name + '.png'), fullPage: true });
      }
      throw error;
    } finally {
      for (const fixture of identityFixtures.values()) { release(fixture.getWaiters);release(fixture.returnWaiters); }
      await page.evaluate(() => { for (const gate of Object.values(window.fixtureJsonGates)) gate.release?.(); });
      await page.close();identityMode = false;
    }
  });
});
