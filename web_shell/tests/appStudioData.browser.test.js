import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);

async function fixture(t, { strict = false, holdRegistry = false, holdDetails = false, view = 'detail', expectedBuildRegistryId = null, noRegistry = false, reviewPage = false, designFallback = false } = {}) {
  const state = { holdRegistry, holdDetails, noRegistry, failOverview: false, designStatus: 200, wrongDesign: false, revision: 1 };
  const requests = [];
  const pending = [];
  const bundle = await build({
    stdin: { contents: `
      import React, {useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import {useAppStudioData} from ${JSON.stringify(path.join(root, 'factory_app/app/admin/pages/useAppStudioData.js'))};
      ${reviewPage ? `import {BrowserRouter, Routes, Route, useNavigate, useParams, useSearchParams} from 'react-router-dom';
      import Review from ${JSON.stringify(path.join(root, 'factory_app/app/admin/pages/AppBuildReviewPage.jsx'))};` : ''}
      ${designFallback ? `import ProjectDocumentWorkspace from ${JSON.stringify(path.join(root, 'factory_app/app/admin/pages/ProjectDocumentWorkspace.jsx'))};
      function ProjectDocuments() {
        const {appId} = useParams();
        const [query] = useSearchParams();
        return <main><h1>Project documents</h1><ProjectDocumentWorkspace appId={appId} artifactVersionId={query.get('document')}/></main>;
      }` : ''}
      window.fixtureToken = 'fixture-token';
      window.mozaiksAuth = {getAccessToken: () => window.fixtureToken};
      window.calls = [];
      const nativeFetch = window.fetch.bind(window);
      window.fetch = async (url, options = {}) => {
        const call = {url, aborted: false, settled: false};
        window.calls.push(call);
        options.signal?.addEventListener('abort', () => { call.aborted = true; });
        try { return await nativeFetch(url, options); }
        finally { call.settled = true; }
      };
      function Data({appId}) {
        const {data, loading, error, refresh} = useAppStudioData(appId, ${JSON.stringify(expectedBuildRegistryId)}, {view: ${JSON.stringify(view)}});
        return <>
          <button onClick={refresh}>Refresh</button>
          <output data-testid="state">{JSON.stringify({loading, error, app: data?.summary?.app?.app_id, revision: data?.summary?.revision, history: data?.buildHistory?.artifact_versions?.[0]?.id, stats: data?.stats, runs: data?.runs, usage: data?.usage})}</output>
        </>;
      }
      function App() {
        ${reviewPage ? 'const navigate = useNavigate();' : ''}
        const [appId, setAppId] = useState('app-a');
        const [mounted, setMounted] = useState(true);
        return <>
          <button onClick={() => { setAppId('app-b'); ${reviewPage ? "navigate('/apps/app-b/activity');" : ''} }}>Open B</button>
          <button onClick={() => setMounted(false)}>Leave</button>
          {mounted ? ${reviewPage ? '<Routes><Route path="/apps/:appId/activity" element={<Review/>}/>' + (designFallback ? '<Route path="/apps/:appId/building" element={<ProjectDocuments/>}/>' : '') + '</Routes>' : '<Data appId={appId}/>'} : <p>Left</p>}
        </>;
      }
      createRoot(document.getElementById('root')).render(${strict ? '<React.StrictMode>' : ''}${reviewPage ? '<BrowserRouter>' : ''}<App/>${reviewPage ? '</BrowserRouter>' : ''}${strict ? '</React.StrictMode>' : ''});
    `, resolveDir: shell, loader: 'jsx' },
    bundle: true, write: false, jsx: 'automatic', format: 'esm',
    nodePaths: [path.join(shell, 'node_modules')],
    alias: { react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom') },
    define: { 'process.env.NODE_ENV': '"development"', 'import.meta.env': '{}' },
    plugins: [{name: 'review-page-boundaries', setup(builder) {
      const stubs = {
        '@mozaiks/chat-ui': 'export const UIToolRenderer=({event})=><output data-testid="workbench">{event.payload.target_app_id}:{event.payload.artifact_version_id}</output>;',
        '@mozaiks/chat-ui/hooks/useWorkflowStart.js': 'export const useWorkflowStart=()=>({startWorkflow:()=>{throw Error("No workflow runs in this fixture");},starting:false,error:null});',
        '@mozaiks/chat-ui/context/ChatUIContext': 'const actor={user:{id:"fixture-owner"},config:{appId:"fixture-host"}}; export const useChatUI=()=>actor;',
        './RefinementControls.jsx': 'export default function Controls(){throw Error("Unexpected revision UI");}',
        '@mozaiks/chat-ui/workspace': 'export const WorkspaceLayout=({children})=><main>{children}</main>;',
        '../../ui/components/StudioShared.jsx': `export const ActionButton=({children,...props})=><button {...props}>{children}</button>;
          export const StudioErrorState=({title,message})=><p role="alert">{title}: {message}</p>;
          export const StudioInlineEmptyState=({title})=><p>{title}</p>;
          export const StudioLoadingState=({label})=><p>{label}</p>;
          export const Panel=({children})=><section>{children}</section>; export const StatusPill=({children})=><span>{children}</span>;
          export const LinkButton=({children,to})=><a href={to}>{children}</a>;`,
        './CarryForwardReportSummary.jsx': 'export default function Report(){return null;}',
        './GenesisImportReview.jsx': 'export default function Genesis(){throw Error("Unexpected Genesis entry");}',
        './AppStudioChrome.jsx': 'export const formatDateTimeLabel=value=>value; export default function Hero({title,appId}){return <h1 data-app={appId}>{title}</h1>;}',
      };
      builder.onResolve({filter:/.*/}, args => Object.hasOwn(stubs,args.path) ? {path:args.path,namespace:'fixture'} : undefined);
      builder.onLoad({filter:/.*/,namespace:'fixture'}, args => ({contents:stubs[args.path],loader:'jsx',resolveDir:shell}));
    }}],
  });
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://fixture');
    if (!url.pathname.startsWith('/api/')) {
      res.setHeader('Content-Type', req.url === '/fixture.js' ? 'text/javascript' : 'text/html');
      res.end(req.url === '/fixture.js' ? bundle.outputFiles[0].text
        : '<!doctype html><html><body><div id="root"></div><script type="module" src="/fixture.js"></script></body></html>');
      return;
    }
    const app = url.searchParams.get('app_id') || url.searchParams.get('build_registry_id')?.replace('registry-', 'app-')
      || (url.pathname.includes('/app-b/') ? 'app-b' : 'app-a');
    const request = { path: url.pathname, app, auth: req.headers.authorization, aborted: false };
    requests.push(request);
    res.on('close', () => { if (!res.writableFinished) request.aborted = true; });
    res.setHeader('Content-Type', 'application/json');
    res.setHeader('Cache-Control', 'no-store');
    if (url.pathname === '/api/studio/overview' && state.failOverview) res.statusCode = 503;
    const reply = () => {
      if (res.destroyed) return;
      if (url.pathname === '/api/studio/apps') {
        res.end(JSON.stringify({ apps: ['a', 'b'].map(id => ({ app_id: `app-${id}`, build_registry_id: state.noRegistry ? null : `registry-${id}` })) }));
      } else if (url.pathname === '/api/studio/overview') {
        res.end(JSON.stringify({ app: { app_id: app, lifecycle_state: 'review', current_build_run: {artifact_version_id: `${app}-v${state.revision}`} }, revision: state.revision }));
      } else if (url.pathname === '/api/admin/stats') {
        res.end(JSON.stringify({tracked_chats:state.revision}));
      } else if (url.pathname === '/api/admin/runs') {
        res.end(JSON.stringify({runs:[{app_id:app,workflow_name:'Recorded workflow',revision:state.revision}]}));
      } else if (url.pathname === '/api/admin/usage') {
        res.end(JSON.stringify({totals:{total_tokens:state.revision*10}}));
      } else if (url.pathname === '/api/studio/build/history') {
        res.end(JSON.stringify({artifact_versions: [state.revision, 0].map(version => ({
          id: `${app}-v${version}`, version_number:version, created_at:'today',
          ...(designFallback ? {
            app_id: app, build_family: 'app_bundle', lifecycle_status: 'draft',
            validation_status: version ? 'pending' : 'passed', app_validation_status: version ? 'pending' : 'passed',
            canonical_inputs_version: {design_docs: `${app}-design-v${version}`},
          } : {}),
        }))}));
      } else if (designFallback && url.pathname === '/api/studio/apps/app-a/documents/app-a-design-v1') {
        res.statusCode = state.designStatus;
        res.end(JSON.stringify({
          dashboard_app_id: 'app-a', dependencies: [], routes: [],
          artifact_version: {id: state.wrongDesign ? 'app-a-design-latest' : 'app-a-design-v1',
            build_family: 'design_docs', version_number: state.wrongDesign ? 4 : 1,
            lifecycle_status: 'current', commit_metadata: {metadata: {summary_payload: {
              overview: state.wrongDesign ? 'Unrequested latest design' : 'Exact saved Reading List design',
            }}},
          },
        }));
      } else if (/\/api\/studio\/build\/artifacts\/[^/]+\/bundle$/.test(url.pathname)) {
        const id = url.pathname.split('/')[5];
        res.end(JSON.stringify({artifact_version_id:id,app_id:app,build_family:'app_bundle',
          workbench:{artifact_version_id:id,target_app_id:app,build_registry_id:url.searchParams.get('build_registry_id'),build_family:'app_bundle'},
          workbench_ui:{component:'AppWorkbench',workflow_name:'AppGenerator'}}));
      } else res.end('{}');
    };
    if ((url.pathname === '/api/studio/apps' && state.holdRegistry)
      || (url.pathname !== '/api/studio/apps' && app === 'app-a' && state.holdDetails)) {
      res.flushHeaders();
      pending.push(reply);
    }
    else reply();
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { pending.forEach(reply => reply()); server.closeAllConnections(); return new Promise(resolve => server.close(resolve)); });
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.goto(`http://127.0.0.1:${server.address().port}${reviewPage ? '/apps/app-a/activity' : ''}`);
  const waitForData = async (app, revision = 1) => page.waitForFunction(({app, revision}) => {
    const value = JSON.parse(document.querySelector('[data-testid="state"]').textContent);
    return !value.loading && !value.error && value.app === app && value.revision === revision;
  }, {app, revision}).catch(async error => {
    throw new Error(`${error.message}: ${await page.getByTestId('state').textContent()}; requests=${JSON.stringify(requests)}`);
  });
  return { page, state, requests, pending, waitForData };
}

test('StrictMode sends one detail batch and explicit refresh fetches fresh data', async t => {
  const {page, state, requests, waitForData} = await fixture(t, {strict: true});
  await waitForData('app-a');
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  const details = requests.filter(request => request.path !== '/api/studio/apps');
  assert.equal(details.length, 10);
  assert.equal(new Set(details.map(request => request.path)).size, 10);
  assert.ok(requests.length <= 12, 'an abandoned registry request must not start another batch');
  const calls = await page.evaluate(() => window.calls);
  assert.equal(calls.filter(call => call.url === '/api/studio/apps').length, 2, 'exercise the real development StrictMode replay');
  assert.equal(calls[0].aborted, true);
  assert.ok(requests.every(request => request.auth === 'Bearer fixture-token'));
  const before = requests.length;
  state.revision = 2;
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await waitForData('app-a', 2);
  assert.equal(requests.length - before, 11);
});

test('navigation aborts a pending registry lookup before it can start an old app batch', async t => {
  const {page, state, requests, pending, waitForData} = await fixture(t, {holdRegistry: true});
  await page.waitForFunction(() => window.calls.length === 1);
  state.holdRegistry = false;
  await page.getByRole('button', {name: 'Open B', exact: true}).click();
  await waitForData('app-b');
  pending.forEach(reply => reply());
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  assert.equal(await page.evaluate(() => window.calls[0].aborted), true);
  assert.equal(requests.filter(request => request.path === '/api/studio/overview' && request.app === 'app-a').length, 0);
  assert.equal(requests.filter(request => request.path === '/api/studio/overview' && request.app === 'app-b').length, 1);
});

test('navigation cancels pending details and unmount cancels the next registry lookup', async t => {
  const {page, state, pending, waitForData} = await fixture(t, {holdDetails: true});
  await page.waitForFunction(() => window.calls.length === 11);
  state.holdDetails = false;
  await page.getByRole('button', {name: 'Open B', exact: true}).click();
  await waitForData('app-b');
  pending.forEach(reply => reply());
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  assert.ok(await page.evaluate(() => window.calls.slice(1, 11).every(call => call.aborted)));
  await waitForData('app-b');
  state.holdRegistry = true;
  const count = await page.evaluate(() => window.calls.length);
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await page.waitForFunction(count => window.calls.length > count, count);
  await page.getByRole('button', {name: 'Leave', exact: true}).click();
  await page.getByText('Left', {exact: true}).waitFor();
  assert.equal(await page.evaluate(() => window.calls.at(-1).aborted), true);
  assert.equal(await page.evaluate(() => window.calls.length), count + 1);
});

test('a current request failure remains visible and explicit refresh can recover', async t => {
  const {page, state, waitForData} = await fixture(t);
  await waitForData('app-a');
  state.failOverview = true;
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await page.waitForFunction(() => JSON.parse(document.querySelector('[data-testid="state"]').textContent).error === 'App summary unavailable.');
  state.failOverview = false;
  state.revision = 2;
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await waitForData('app-a', 2);
});


test('overview sends only its summary, runs and usage detail reads under StrictMode', async t => {
  const {page, requests, waitForData} = await fixture(t, {strict: true, view: 'overview'});
  await waitForData('app-a');
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  const details = requests.filter(request => request.path !== '/api/studio/apps');
  assert.equal(details.length, 3);
  assert.deepEqual(details.map(request => request.path).sort(), ['/api/admin/runs','/api/admin/usage','/api/studio/overview']);
  assert.ok(requests.every(request => request.auth === 'Bearer fixture-token'));
  const before = requests.length;
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await page.waitForFunction(count => window.calls.length >= count + 4 && window.calls.every(call => call.settled), before);
  assert.equal(requests.length - before, 4);
});


test('Review reads only fresh owned summary/history through StrictMode and explicit refresh', async t => {
  const {page, state, requests, waitForData} = await fixture(t, {strict: true, view: 'review'});
  await waitForData('app-a');
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  assert.deepEqual(requests.filter(row => row.path !== '/api/studio/apps').map(row => row.path).sort(),
    ['/api/studio/build/history', '/api/studio/overview']);
  const calls = await page.evaluate(() => window.calls);
  assert.equal(calls.filter(row => row.url === '/api/studio/apps').length, 2);
  assert.equal(calls[0].aborted, true);
  assert.ok(requests.every(row => row.auth === 'Bearer fixture-token'));
  const before = requests.length;
  state.revision = 2;
  await page.evaluate(() => {window.fixtureToken = 'refreshed-fixture-token';});
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await waitForData('app-a', 2);
  assert.equal(JSON.parse(await page.getByTestId('state').textContent()).history, 'app-a-v2');
  assert.equal(requests.length - before, 3);
  assert.ok(requests.slice(before).every(row => row.auth === 'Bearer refreshed-fixture-token'));
});

test('Review aborts pending app details, rejects stale repaint and cancels unmounted registry lookup', async t => {
  const {page, state, pending, requests, waitForData} = await fixture(t, {view: 'review', holdDetails: true});
  await page.waitForFunction(() => window.calls.length === 3);
  state.holdDetails = false;
  await page.getByRole('button', {name: 'Open B', exact: true}).click();
  await waitForData('app-b');
  pending.forEach(reply => reply());
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  assert.ok(await page.evaluate(() => window.calls.slice(1, 3).every(call => call.aborted)));
  await waitForData('app-b');
  assert.deepEqual(requests.filter(row => row.app === 'app-b').map(row => row.path).sort(),
    ['/api/studio/build/history', '/api/studio/overview']);
  state.holdRegistry = true;
  const before = await page.evaluate(() => window.calls.length);
  await page.getByRole('button', {name: 'Refresh', exact: true}).click();
  await page.waitForFunction(count => window.calls.length === count + 1, before);
  await page.getByRole('button', {name: 'Leave', exact: true}).click();
  assert.equal(await page.evaluate(() => window.calls.at(-1).aborted), true);
});

test('Review without a Factory binding never reads history', async t => {
  const {page, requests, waitForData} = await fixture(t, {view: 'review', noRegistry: true});
  await waitForData('app-a');
  assert.deepEqual(requests.map(row => row.path), ['/api/studio/apps', '/api/studio/overview']);
  assert.equal(JSON.parse(await page.getByTestId('state').textContent()).history, undefined);
});

test('Review verifies the expected app/build association before reading another app', async t => {
  const {page, requests, waitForData} = await fixture(t, {view: 'review', expectedBuildRegistryId: 'registry-a'});
  await waitForData('app-a');
  const before = requests.length;
  await page.getByRole('button', {name: 'Open B', exact: true}).click();
  await page.waitForFunction(() => JSON.parse(document.querySelector('[data-testid="state"]').textContent).error === 'App build association does not match the registry.');
  assert.deepEqual(requests.slice(before).map(row => row.path), ['/api/studio/apps']);
});

test('the actual Review route uses bounded reads and retains saved-version selection on desktop and mobile', async t => {
  const {page, requests} = await fixture(t, {strict: true, reviewPage: true});
  for (const width of [1280, 390]) {
    await page.setViewportSize({width, height: 800});
    if (width === 390) await page.reload();
    await page.getByRole('heading', {name: 'Build Review', exact: true}).waitFor();
    await page.getByTestId('workbench').filter({hasText: 'app-a:app-a-v1'}).waitFor();
    assert.equal(await page.getByRole('heading', {name: 'Build Review', exact: true}).getAttribute('data-app'), 'app-a');
    await page.getByLabel('Starting version').selectOption('app-a-v0');
    await page.getByTestId('workbench').filter({hasText: 'app-a:app-a-v0'}).waitFor();
    assert.equal(await page.getByRole('button', {name: 'Continue in chat', exact: true}).isDisabled(), true);
    await page.getByLabel('Starting version').selectOption('app-a-v1');
    await page.getByTestId('workbench').filter({hasText: 'app-a:app-a-v1'}).waitFor();
    assert.equal(await page.getByRole('button', {name: 'Continue in chat', exact: true}).isEnabled(), true);
  }
  await page.getByRole('button', {name: 'Open B', exact: true}).click();
  await page.getByTestId('workbench').filter({hasText: 'app-b:app-b-v1'}).waitFor();
  assert.equal(await page.getByRole('heading', {name: 'Build Review', exact: true}).getAttribute('data-app'), 'app-b');
  assert.ok(requests.every(row => ['/api/studio/apps', '/api/studio/overview', '/api/studio/build/history'].includes(row.path)
    || /\/api\/studio\/build\/artifacts\/[^/]+\/bundle$/.test(row.path)));
  assert.ok(requests.every(row => row.auth === 'Bearer fixture-token'));
});


test('first unverified app links to its exact saved design through Project Documents', async t => {
  const {page, requests, state} = await fixture(t, {reviewPage:true, designFallback:true});
  const design = page.getByRole('link', {name:'View saved design', exact:true});
  await design.waitFor();
  assert.equal(await design.getAttribute('href'), '/apps/app-a/building?document=app-a-design-v1');
  assert.equal(await page.getByText('The app is not running yet.', {exact:false}).count(), 1);
  await page.getByLabel('Starting version').selectOption('app-a-v0');
  await design.waitFor({state:'hidden'});
  await page.getByLabel('Starting version').selectOption('app-a-v1');
  await design.click();
  await page.getByRole('heading', {name:'Project documents', exact:true}).waitFor();
  assert.equal(new URL(page.url()).searchParams.get('document'), 'app-a-design-v1');
  await page.getByText('Exact saved Reading List design', {exact:true}).waitFor();
  await page.getByText(/^Version 1/).waitFor();
  assert.equal(requests.filter(row => row.path === '/api/studio/apps/app-a/documents/app-a-design-v1'
    && row.auth === 'Bearer fixture-token').length, 1);

  state.wrongDesign = true;
  await page.reload();
  await page.getByRole('alert').filter({hasText:'does not match the selected version'}).waitFor();
  assert.equal(await page.getByText('Unrequested latest design').count(), 0);

  for (const status of [403, 404]) {
    state.designStatus = status;
    state.wrongDesign = false;
    await page.reload();
    await page.getByRole('alert').filter({hasText:'unavailable to this account'}).waitFor();
    assert.equal(await page.getByText('Exact saved Reading List design').count(), 0);
  }
  assert.equal(requests.filter(row => row.path.includes('/sandbox') || row.path.includes('/workflows/trigger')).length, 0);
});

test('Usage retains metering, runs and chat totals with only its required authenticated reads', async t => {
  const {page, state, requests, waitForData} = await fixture(t, {strict:true, view:'usage'});
  await waitForData('app-a');
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  assert.deepEqual(requests.filter(row => row.path !== '/api/studio/apps').map(row => row.path).sort(),
    ['/api/admin/runs','/api/admin/stats','/api/admin/usage','/api/studio/overview']);
  let value=JSON.parse(await page.getByTestId('state').textContent());
  assert.equal(value.stats.tracked_chats,1);
  assert.equal(value.usage.totals.total_tokens,10);
  assert.equal(value.runs.runs[0].app_id,'app-a');
  assert.equal(value.history,undefined);
  assert.ok(requests.every(row => row.auth === 'Bearer fixture-token'));
  const calls=await page.evaluate(() => window.calls);
  assert.equal(calls.filter(row => row.url === '/api/studio/apps').length,2);
  assert.equal(calls[0].aborted,true);
  const before=requests.length;
  state.revision=2;
  await page.evaluate(() => {window.fixtureToken='refreshed-fixture-token';});
  await page.getByRole('button',{name:'Refresh',exact:true}).click();
  await waitForData('app-a',2);
  assert.equal(requests.length-before,5);
  assert.ok(requests.slice(before).every(row => row.auth === 'Bearer refreshed-fixture-token'));
  value=JSON.parse(await page.getByTestId('state').textContent());
  assert.equal(value.stats.tracked_chats,2);
  assert.equal(value.usage.totals.total_tokens,20);
});

test('Usage cancels old-app reads and keeps the next app bound to its own registry', async t => {
  const {page,state,pending,requests,waitForData}=await fixture(t,{view:'usage',holdDetails:true});
  await page.waitForFunction(() => window.calls.length===5);
  state.holdDetails=false;
  await page.getByRole('button',{name:'Open B',exact:true}).click();
  await waitForData('app-b');
  pending.forEach(reply => reply());
  await page.waitForFunction(() => window.calls.every(call => call.settled));
  assert.ok(await page.evaluate(() => window.calls.slice(1,5).every(call => call.aborted)));
  assert.deepEqual(requests.filter(row => row.app==='app-b').map(row => row.path).sort(),
    ['/api/admin/runs','/api/admin/stats','/api/admin/usage','/api/studio/overview']);
  assert.equal(JSON.parse(await page.getByTestId('state').textContent()).runs.runs[0].app_id,'app-b');
});
