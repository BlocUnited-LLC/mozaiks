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
const design = (id, version, lifecycle, text) => ({
  id, app_id: 'notes', build_family: 'design_docs', build_key: 'design_docs', version_number: version,
  lifecycle_status: lifecycle, validation_status: 'skipped', created_at: '2026-11-30T10:00:00Z',
  canonical_inputs_version: { concept: 'concept-pinned' },
  commit_metadata: { metadata: { summary_payload: { frontend_markdown: text } } },
});
const old = design('design-old', 1, 'superseded', 'The selected historical design');
const current = design('design-current', 2, 'current', 'The current design');
const origin = { build_registry_id: 'registry', target_app_id: 'notes', artifact_version_id: 'design-old', build_family: 'design_docs' };

test('Project opens exact historical versions, revises or resumes, and preserves saved context on desktop and mobile', async t => {
  const bundle = await build({
    stdin: { contents: `import React from 'react';import{createRoot}from'react-dom/client';import{BrowserRouter,Routes,Route,useParams}from'react-router-dom';
      import Project from ${JSON.stringify(path.join(pages, 'AppProjectPanel.jsx'))};
      import ValueEngine from ${JSON.stringify(path.join(pages, 'AppValueEnginePanel.jsx'))};
      import PeerQuestion from ${JSON.stringify(path.join(pages, 'ValuePeerReviewPage.jsx'))};
      import WorkflowUIRouter from '@mozaiks/chat-ui/core/WorkflowUIRouter.js';
      import {registerComponent} from '@mozaiks/chat-ui/registry/componentRegistry.js';
      import ConceptBlueprint from ${JSON.stringify(path.join(root, 'factory_app/workflows/ValueEngine/ui/ValueEngine/components/ConceptBlueprint.js'))};
      import MarketDiscovery from ${JSON.stringify(path.join(root, 'factory_app/workflows/ValueEngine/ui/ValueEngine/components/MarketDiscovery.jsx'))};
      registerComponent('ValueEngine:ConceptBlueprint', ConceptBlueprint);
      registerComponent('ValueEngine:MarketDiscovery', MarketDiscovery);
      if (window.testExtension) registerComponent('ValueEngineExtension', React.lazy(async () => ({
        default: function Extension(props) {
          const [added, setAdded] = React.useState(false);
          window.extension = props;
          if (props.surface === 'discovery') return <p>Research available</p>;
          return <div>
            <button onClick={() => props.openChat ? props.openChat() : setAdded(true)}>Explore idea</button>
            {added && <p>Evidence for {props.validationPlan.audience}</p>}
          </div>
        }
      })));
      function Conversation() {
        const [turn, setTurn] = React.useState(0);
        window.reconnect = () => setTurn(value => value + 1);
        return <><p>Keep my idea private</p>
          <WorkflowUIRouter payload={{...window.testPayload}} toolName={window.testToolName || 'save_value_manifest'} toolCallId="event-in-review"
            onResponse={value => window.decisions.push(value)} />
          <span>Reconnects {turn}</span></>
      }
      import BuildsInProgress from ${JSON.stringify(path.join(pages, 'BuildsInProgress.jsx'))};
      function Selected(){const{appId}=useParams();return <Project appId={appId} buildRegistryId="registry" dataMode="live" app={{build_registry_id:'registry',app_id:'notes',status:'active'}}/>;}
      createRoot(document.getElementById('root')).render(<BrowserRouter><Routes>
        <Route path="/peer-review" element={<PeerQuestion/>}/>
        <Route path="/apps" element={<BuildsInProgress apps={[{build_registry_id:"draft-registry",app_id:"new-notes",status:"draft"}]}/>}/>
        <Route path="/apps/:appId/value-engine" element={<ValueEngine appId="selected" buildRegistryId="registry" app={{build_registry_id:"registry",app_id:"notes"}}/>}/>
        <Route path="/apps/:appId/building" element={<Selected/>}/>
        <Route path="/chat" element={window.testPayload ? <Conversation/> : <h1>Saved workflow session</h1>}/>
      </Routes></BrowserRouter>);`, resolveDir: shell, loader: 'jsx' },
    define: { 'process.env': '{}', 'process.env.NODE_ENV': '"test"', 'import.meta.env': '{}' },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx', '.png': 'dataurl' },
    nodePaths: [path.join(shell, 'node_modules')], alias: {
      react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom'),
      'react-router-dom': path.join(shell, 'node_modules/react-router-dom'), 'react-icons': path.join(shell, 'node_modules/react-icons'),
      '@mozaiks/chat-ui/ui': path.join(root, 'chat-ui/src/ui/index.js'),
      '@mozaiks/chat-ui': path.join(root, 'chat-ui/src'),
      '@mozaiks/chat-ui/admin/appStudioModel.js': path.join(root, 'chat-ui/src/admin/appStudioModel.js'),
      '@mozaiks/chat-ui/hooks/useWorkflowStart.js': path.join(root, 'chat-ui/src/hooks/useWorkflowStart.js'),
    },
    plugins: [{ name: 'host-context', setup(builder) {
      builder.onResolve({filter:/^\.\/ui\/index\.js$/}, args => args.importer.endsWith('WorkflowUIRouter.js')
        ? {path:'core',namespace:'fallback'} : undefined);
      builder.onLoad({filter:/.*/,namespace:'fallback'}, () => ({contents:'export default {}'}));
      builder.onResolve({ filter: /ChatUIContext$/ }, args => ({ path: args.path, namespace: 'fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({ contents: `import {useSyncExternalStore} from 'react';
        let context={user:{id:'owner',app_id:'studio-host'},config:{appId:'studio-host'},auth:{getAccessToken:()=> 'fixture-token'}};
        const listeners=new Set();window.mozaiksAuth=context.auth;
        window.switchDocumentActor=()=>{context={...context,user:{id:'foreign',app_id:'studio-host'},auth:{getAccessToken:()=> 'foreign-token'}};window.mozaiksAuth=context.auth;listeners.forEach(listener=>listener());};
        export const useChatUI=()=>useSyncExternalStore(listener=>{listeners.add(listener);return()=>listeners.delete(listener);},()=>context);` }));
    } }],
  });
  const stylesheet = path.join(shell, 'styles.css');
  const styles = await postcss([tailwindcss()]).process((await fs.readFile(stylesheet, 'utf8'))
    + '\n@source "' + pages.replaceAll('\\', '/') + '";\n@source "' + path.join(root, 'chat-ui/src/ui').replaceAll('\\', '/') + '";', { from: stylesheet });
  let mode = 'complete';
  let pending = null;
  const posts = [];
  const reads = [];
  const auth = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost');
    if (url.pathname.startsWith('/api/')) {
      auth.push(req.headers.authorization);res.setHeader('Content-Type', 'application/json');
      if (req.method === 'POST') {
        let raw = '';for await (const part of req) raw += part;
        const body = raw ? JSON.parse(raw) : null;posts.push({ path: url.pathname, body });
        if (url.pathname.endsWith('/resume')) {
          if (mode === 'resume-race') { res.statusCode = 409;res.end(JSON.stringify({ detail: 'Workflow finished' }));return; }
          res.end(JSON.stringify({ chat_id: 'unfinished-chat', workflow_id: 'DesignDocs', app_id: 'studio-host' }));return;
        }
        if (url.pathname.endsWith('/decisions/resolve')) { pending = null;res.end(JSON.stringify({ session_state: {} }));return; }
        if (body.trigger_source === 'manual') { res.end(JSON.stringify({ workflow_id: 'ValueEngine', chat_id: 'draft-chat', app_id: 'studio-host' }));return; }
        if (body.trigger_payload.harness_action) { pending = null;res.end(JSON.stringify({ execution_mode: 'workflow', chat_id: 'new-revision-chat', workflow_id: 'DesignDocs' }));return; }
        pending = { decision_id: 'decision-one', change_request_id: 'change-one', revision_id: 'revision-one',
          decision_type: 'workflow_reentry', message: 'Review this exact design revision', rationale: 'Only the selected baseline and declared dependents are used.',
          metadata: { document_origin: origin }, trigger_payload: body.trigger_payload,
          actions: [{ action_id: 'confirm_recommended_workflow', label: 'Continue revision', action_type: 'run_workflow' }] };
        res.end(JSON.stringify({ execution_mode: 'harness_decision', harness_decision: pending }));return;
      }
      if (url.pathname === '/api/studio/build/history') { res.end(JSON.stringify({ artifact_versions: url.searchParams.get('build_registry_id') === 'draft-registry' ? [] : [current, old] }));return; }
      if (url.pathname === '/api/session/state') { res.end(JSON.stringify({ session_state: { pending_harness_decision: pending } }));return; }
      if (url.pathname.includes('/documents/')) {
        const id = url.pathname.split('/').at(-1);reads.push(id);
        if (mode === 'denied' || req.headers.authorization === 'Bearer foreign-token') { res.statusCode = 404;res.end('{}');return; }
        const artifact = id === current.id ? current : old;
        const unfinished = mode === 'unfinished' || mode === 'resume-race';
        res.end(JSON.stringify({ dashboard_app_id: 'selected', artifact_version: artifact,
          dependencies: [{ build_family: 'concept', artifact_version_id: 'concept-pinned', available: true, version_number: 3, lifecycle_status: 'superseded' }],
          routes: [{ change_class: 'patch', workflow_sequence: 'design_patch', workflows: ['DesignDocs'], affected_declarative_families: ['design_docs'] }],
          resume: unfinished ? { chat_id: 'unfinished-chat', workflow_id: 'DesignDocs', app_id: 'studio-host' } : null,
          refinement: unfinished ? null : { app_id: 'studio-host', build_registry_id: 'registry', artifact_kind: 'design_docs', artifact_key: 'design_docs', artifact_version_id: artifact.id },
        }));return;
      }
      res.statusCode = 404;res.end('{}');return;
    }
    res.setHeader('Content-Type', url.pathname === '/fixture.js' ? 'text/javascript' : 'text/html');
    res.end(url.pathname === '/fixture.js' ? bundle.outputFiles[0].text : '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><style>' + styles.css + '</style><div id="root" class="p-4"></div><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections();server.close(resolve); }));
  const browser = await chromium.launch();t.after(() => browser.close());
  const base = 'http://127.0.0.1:' + server.address().port;
  for (const width of [390, 1280]) await t.test(width + 'px', async () => {
    mode = 'complete';pending = null;posts.length = 0;reads.length = 0;
    const page = await browser.newPage({ viewport: { width, height: 844 } });page.setDefaultTimeout(5000);
    const errors = [];page.on('pageerror', err => errors.push(err.message));
    try {
      await page.goto(base + '/apps/selected/building');
      await page.getByText('All versions (2)', { exact: true }).click();
      await page.getByRole('button', { name: /Design · Version 1/ }).click();
      await expect(page).toHaveURL(/document=design-old/);
      await expect(page.getByText('The selected historical design', { exact: true })).toBeVisible();
      assert.deepEqual(reads, ['design-old']);
      await page.getByText('Inputs and connected workflows', { exact: true }).click();
      await expect(page.getByRole('link', { name: /Idea & value · Version 3/ })).toHaveAttribute('href', '/apps/selected/building?document=concept-pinned');
      await expect(page.getByText('Affected: Design', { exact: true })).toBeVisible();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), 'Document workspace must fit its viewport');
      await page.getByRole('button', { name: 'Revise this version', exact: true }).click();
      await page.locator('textarea').fill('Keep this design and adjust the spacing');
      await chooseOpenAIForStart(page, page.getByRole('button', { name: 'Prepare revision', exact: true }));
      await expect(page.getByText('Review this exact design revision', { exact: true })).toBeVisible();
      assert.equal(posts[0].body.trigger_payload.refinement_request.artifact_version_id, 'design-old');
      assert.equal(posts[0].body.trigger_payload.refinement_request.source_surface, 'project_document');
      assert.equal(posts[0].body.build_registry_id, 'registry');
      assert.equal(posts[0].body.app_id, 'studio-host');
      await page.getByRole('button', { name: 'Continue revision', exact: true }).click();
      await expect(page).toHaveURL(/chat_id=new-revision-chat/);
      mode = 'unfinished';
      await page.goto(base + '/apps/selected/building?document=design-old');
      await expect(page.getByRole('button', { name: 'Resume workflow', exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Revise this version', exact: true })).toHaveCount(0);
      await page.getByRole('button', { name: 'Resume workflow', exact: true }).click();
      await expect(page).toHaveURL(/chat_id=unfinished-chat/);
      assert.ok(posts.some(entry => entry.path.endsWith('/documents/design-old/resume')));
      mode = 'resume-race';
      await page.goto(base + '/apps/selected/building?document=design-old');
      await page.getByRole('button', { name: 'Resume workflow', exact: true }).click();
      await expect(page.getByRole('alert')).toHaveText(/could not be confirmed/);
      await expect(page).toHaveURL(/document=design-old/);
      mode = 'denied';
      await page.goto(base + '/apps/selected/building?document=design-old');
      await expect(page.getByRole('alert')).toHaveText('This saved document is unavailable to this account.');
      await expect(page.getByText('The selected historical design', { exact: true })).toHaveCount(0);
      mode = 'complete';
      await page.goto(base + '/apps/selected/building?document=design-old');
      await expect(page.getByText('The selected historical design', { exact: true })).toBeVisible();
      await page.evaluate(() => window.switchDocumentActor());
      await expect(page.getByText('The selected historical design', { exact: true })).toHaveCount(0);
      await expect(page.getByRole('alert')).toHaveText('This saved document is unavailable to this account.');
      await expect(page.getByRole('button', { name: 'Revise this version', exact: true })).toHaveCount(0);
      assert.deepEqual(errors, []);
    } finally { await page.close(); }
  });
  for (const width of [390, 1280]) await t.test('Project groups the exact saved idea and keeps its full details at ' + width + 'px', async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    const summary = {
      app_name: 'Garden calendar', concept_overview: 'Plan work in the shared garden.',
      target_user: 'Garden members', value_proposition: 'Coordinate harvests.',
      core_jobs: ['Plan a harvest', 'Claim a shift'], approved_scope: ['Shift sign-up'], deferred_scope: [],
      opportunity_review: { agent_message: 'Demand is unverified.', next_check: 'Interview members.' },
      surface_candidate_hints: [{ label: 'Shifts', owner_hint: 'Garden coordinator' }],
      review_id: 'internal-id', additional_notes: 'Future field ' + 'x'.repeat(180),
    };
    await page.route('**/api/studio/apps/selected/documents/concept-pinned', route => route.fulfill({ json: {
      dashboard_app_id: 'selected', artifact_version: {
        ...old, id: 'concept-pinned', build_family: 'concept', build_key: 'concept', version_number: 3,
        commit_metadata: { metadata: { summary_payload: summary } },
      },
      dependencies: [], routes: [],
    } }));
    try {
      const text = label => page.getByText(label, { exact: true });
      await page.goto(base + '/apps/selected/building?document=design-old');
      await text('Inputs and connected workflows').click();
      await page.getByRole('link', { name: /Idea & value · Version 3/ }).click();
      await expect(page).toHaveURL(/document=concept-pinned/);
      await expect(page.getByRole('heading', { name: summary.app_name })).toBeVisible();
      await expect(text(summary.concept_overview)).toBeVisible();
      await expect(text(summary.target_user)).toBeVisible();
      await expect(text(summary.approved_scope[0])).toBeHidden();
      await expect(text('Review ID')).toHaveCount(0);
      await text('What to build').press('Enter');
      await expect(text(summary.approved_scope[0])).toBeVisible();
      await expect(text(summary.core_jobs[1])).toBeVisible();
      await expect(text('Deferred scope')).toHaveCount(0);
      await text('Evidence and testing').click();
      await expect(text(summary.opportunity_review.agent_message)).toBeHidden();
      await text('Opportunity review').click();
      await expect(text(summary.opportunity_review.agent_message)).toBeVisible();
      await text('Design and implementation').click();
      await text('Surface candidate hints').click();
      await expect(text('Garden coordinator')).toBeVisible();
      await text('Document details').click();
      await expect(text(summary.additional_notes)).toBeVisible();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
      await page.getByRole('button', { name: 'Show raw' }).click();
      assert.deepEqual(JSON.parse(await page.locator('pre').innerText()), summary);
      await page.goBack();
      await expect(text('The selected historical design')).toBeVisible();
      await expect(text('What to build')).toHaveCount(0);
      await page.goForward();
      await expect(text(summary.target_user)).toBeVisible();
      await expect(text(summary.approved_scope[0])).toBeHidden();
    } finally { await page.close(); }
  });
  for (const description of ['', 'Private shelter staffing brief']) await t.test(
    'Value Engine starts one chat with model choice and resumes ' + (description ? 'a saved idea' : 'an empty draft'), async () => {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    let idea = { dashboard_app_id: 'selected', target_app_id: 'notes', build_registry_id: 'registry',
      host_app_id: 'studio-host', description, revision: 'd'.repeat(64), started: false };
    const attempts = [];
    const app = base + '/apps/selected/value-engine';
    await page.route('**/api/**', route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (request.headers().authorization !== 'Bearer fixture-token') return route.fulfill({status:403, json:{}});
      if (path === '/api/studio/build/history') return route.fulfill({ json: { app_id: 'notes', artifact_versions: [] } });
      if (path === '/api/studio/apps/selected/value-engine/idea') return route.fulfill({ contentType: 'application/json', body: JSON.stringify(idea) });
      if (path === '/api/workflows/trigger') {
        attempts.push(request.postDataJSON());
        idea.started = true;
        return route.fulfill({ json: { app_id: 'studio-host', workflow_id: 'ValueEngine', chat_id: 'exact-first' } });
      }
      return route.fulfill({ status: 404, json: {} });
    });
    try {
      await page.goto(app);
      const start = page.getByRole('button', { name: 'Start Value Engine' });
      await expect(start).toBeVisible();
      const payload = { dashboard_app_id: 'selected', revision: idea.revision };
      if (description) {
        await expect(page.getByText(description)).toBeVisible();
        await page.getByText(/Already asked potential users/).click();
        payload.peer_notes = 'The weekend shift is hardest to fill.';
        await page.getByLabel(/Notes from real conversations/).fill(payload.peer_notes);
      } else {
        await expect(page.getByText(/Already asked potential users/)).toHaveCount(0);
        await expect(page.getByRole('link', { name: 'Open Project' })).toHaveAttribute('href', '/apps/selected/building');
        await page.getByText('SWOT analysis', { exact: true }).press('Enter');
        await expect(page.getByText('What need might still be unmet?')).toBeVisible();
      }
      assert.equal(attempts.length, 0);
      await chooseOpenAIForStart(page, start);
      await expect(page).toHaveURL(/workflow=ValueEngine&chat_id=exact-first&app_id=studio-host$/);
      assert.equal(attempts.length, 1);
      assert.equal(attempts[0].action_id, 'open_saved_value_idea');
      assert.deepEqual(attempts[0].trigger_payload, payload);
      assert.deepEqual(attempts[0].context_variables, {});
      if (description) assert.ok(!JSON.stringify(attempts).includes(description));
      await page.goto(app);
      await page.getByRole('button', { name: 'Resume Value Engine' }).evaluate(button => { button.click();button.click(); });
      await expect(page).toHaveURL(/workflow=ValueEngine&chat_id=exact-first&app_id=studio-host$/);
      assert.equal(attempts.length, 2);
      assert.deepEqual(attempts[1].trigger_payload, { dashboard_app_id: 'selected', revision: idea.revision });
      idea.target_app_id = 'other';
      await page.goto(app);
      await expect(page.getByRole('alert')).toBeVisible();
      await expect(page.getByRole('button', { name: /Value Engine/ })).toHaveCount(0);
      if (description) await expect(page.getByText(description)).toHaveCount(0);
      idea = null;
      await page.goto(app);
      await expect(page.getByRole('link', { name: 'Open Project' })).toBeVisible();
      await expect(page.getByRole('button', { name: /Value Engine/ })).toHaveCount(0);
    } finally { await page.close(); }
  });
  for (const width of [390, 1280]) await t.test('Value Engine reads the owned concept and resumes on click at ' + width + 'px', async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    const url = base + '/apps/selected/value-engine';
    const concept = { id: 'concept-v2', app_id: 'notes', build_family: 'concept', build_key: 'concept',
      version_number: 2, lifecycle_status: 'current', validation_status: 'skipped',
      commit_metadata: { metadata: { summary_payload: {
        app_id: 'notes', value_proposition: 'Find the right volunteer before the next shift.',
        target_user: 'Shelter coordinators', core_jobs: ['Fill a shift'], approved_scope: ['Invite volunteers'],
        comparison: { current_approach: 'Call volunteers.', limitation: 'Calls take too long.',
          proposed_difference: 'Match by availability.', outcome_measure: 'Minutes to find cover.', basis: 'hypothesis' },
        status: 'approved',
      } } } };
    const resume = { chat_id: 'concept-chat', workflow_id: 'ValueEngine', app_id: 'studio-host' };
    const records = [concept];
    const requests = [];
    await page.route('**/api/**', route => {
      const request = route.request();
      const path = new URL(request.url());
      requests.push([request.method(), path.pathname + path.search]);
      if (path.pathname === '/api/studio/build/history') return route.fulfill({ json: { app_id: 'notes', artifact_versions: records } });
      if (request.headers().authorization !== 'Bearer fixture-token') return route.fulfill({ status: 403, json: {} });
      if (path.pathname === '/api/studio/apps/selected/documents/concept-v2') {
        return route.fulfill({ json: { dashboard_app_id: 'selected', artifact_version: concept,
          resume: concept.commit_metadata.metadata.summary_payload.status === 'draft' ? resume : null } });
      }
      if (path.pathname === '/api/studio/apps/selected/documents/concept-v2/resume') return route.fulfill({ json: resume });
      return route.fulfill({ status: 404, json: {} });
    });
    try {
      await page.goto(url);
      await expect(page.getByText('Approved', { exact: true })).toBeVisible();
      await expect(page.getByText('Shelter coordinators')).toBeVisible();
      await expect(page.getByText('Find the right volunteer before the next shift.')).toBeVisible();
      await expect(page.getByText('Invite volunteers')).toBeVisible();
      const swot = page.locator('details').filter({ has: page.getByText('SWOT analysis', { exact: true }) });
      await expect(swot.getByText('Strengths')).toBeHidden();
      await swot.locator('summary').press('Enter');
      await expect(swot.locator('dt')).toHaveText(['Strengths', 'Weaknesses', 'Opportunities', 'Threats']);
      await expect(swot.getByText('Match by availability.')).toBeVisible();
      await expect(swot.getByText('Calls take too long.')).toBeVisible();
      await expect(swot.getByText('Call volunteers.')).toBeVisible();
      await expect(swot.getByText(/possibilities to test/)).toBeVisible();
      await expect(page.getByRole('link', { name: 'Open concept in Project' })).toHaveAttribute('href', '/apps/selected/building?document=concept-v2');
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
      assert.deepEqual(requests, [
        ['GET', '/api/studio/build/history?build_registry_id=registry&build_family=concept&build_key=concept&limit=25'],
        ['GET', '/api/studio/apps/selected/documents/concept-v2'],
      ]);
      await page.evaluate(() => window.switchDocumentActor());
      await expect(page.getByRole('alert')).toBeVisible();
      await expect(page.getByText('Shelter coordinators')).toHaveCount(0);
      await expect(swot).toHaveCount(0);
      records.length = 0;
      await page.goto(url);
      await expect(page.getByRole('link', { name: 'Open Project' })).toHaveAttribute('href', '/apps/selected/building');
      records.push(concept);
      concept.commit_metadata.metadata.summary_payload.status = 'draft';
      await page.goto(url);
      await expect(page.getByText('Awaiting review')).toBeVisible();
      await expect(page.getByText('Invite volunteers')).toHaveCount(0);
      assert.ok(requests.every(([method]) => method === 'GET'));
      await page.getByRole('button', { name: 'Resume workflow' }).click();
      await expect(page).toHaveURL(/workflow=ValueEngine&chat_id=concept-chat&app_id=studio-host/);
      assert.deepEqual(requests.filter(([method]) => method === 'POST'), [
        ['POST', '/api/studio/apps/selected/documents/concept-v2/resume'],
      ]);
    } finally { await page.close(); }
  });
  await t.test('A peer only sees the reviewed question and sends one reply', async () => {
    const page = await browser.newPage({viewport:{width:390,height:844}})
    const token = 'Q'.repeat(43)
    const sent = []
    await page.route('**/api/**', route => {
      const request = route.request()
      assert.equal(request.method(),'POST')
      assert.equal(request.url().includes(token),false)
      const data = request.postDataJSON()
      if (request.url().endsWith('/peer-review')) {
        assert.deepEqual(data,{token})
        return route.fulfill({json:{question:'What would you add to your current roster?'}})
      }
      assert.ok(request.url().endsWith('/peer-reply'))
      sent.push(data)
      return route.fulfill({json:{success:true}})
    })
    try {
      await page.goto(base + '/peer-review#' + token)
      await expect(page.getByText('What would you add to your current roster?')).toBeVisible()
      await page.getByLabel('Your response').fill('Find qualified cover.')
      await page.getByRole('button',{name:'Send response'}).evaluate(button=>{button.click();button.click()})
      await expect(page.getByText(/response has been shared/)).toBeVisible()
      assert.deepEqual(sent,[{token,reply:'Find qualified cover.'}])
    } finally { await page.close() }
  })
  for (const extension of [false, true]) await t.test(
    'Market comparison continues to a draft ' + (extension ? 'with a research option' : 'without advertising Boost'),
    async () => {
      const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
      try {
        await page.addInitScript(enabled => {
          window.testToolName = 'record_opportunity_review';
          window.testPayload = { workflow_name: 'ValueEngine', component_type: 'MarketDiscovery',
            review_id: 'market-review', opportunity_review: { decision_focus: 'feature', task: 'Cover a shift' } };
          window.testExtension = enabled;
          window.decisions = [];
        }, extension);
        await page.goto(base + '/chat');
        const comparison = page.getByRole('region', { name: 'Compare the market' });
        await expect(comparison).toBeVisible();
        await expect(comparison.getByRole('heading', { name: 'Is this feature worth adding?' })).toBeVisible();
        if (extension) await expect(comparison.getByText('Research available')).toBeVisible();
        else await expect(comparison).not.toContainText('Boost');
        await comparison.getByRole('button', { name: extension ? 'Continue without Boost' : 'Continue to draft', exact: true }).click();
        await expect(comparison.getByRole('status')).toHaveText('Comparison recorded.');
        assert.deepEqual(await page.evaluate(() => window.decisions), [{ action: 'continue', review_id: 'market-review' }]);
      } finally { await page.close(); }
    });
  await t.test('Value Engine keeps validation, edits and an optional extension in the same registered artifact', async () => {
    const plan = {audience: 'Coordinators', assumption: 'They lose time on shift cover.', experiment: 'Try five simulated shifts.',
      success_criteria: 'Four covered in a minute.', reconsideration_criteria: 'Three remain uncovered.'};
    const concept = {app_id:'notes', review_id:'review-two', status:'draft', value_proposition:'Find a shift replacement',
      validation_plan: plan, target_user: 'Shelter coordinators',
      market_evidence: {report_id:'c'.repeat(64), summary:'Test both workflows.\nRoster · Coverage reminder. https://example.test/roster'},
      opportunity_review: {decision_focus:'feature', industry:'Community services',task:'Replace a volunteer',
        switching_reason:'Avoid losing coverage during a handover.',peer_question:'What would you change about the roster?',
        unmet_need:'Fill gaps before the handover.',
        peer_hypotheses:['A coordinator might prefer text.'],alternatives:[{name:'Group message',feature:'Broadcast',
          problem_served:'Find a volunteer quickly.',limitation:'No substitution checks.',basis:'hypothesis'}]},
      comparison: {current_approach:'Text everyone on the roster.', limitation:'Replies miss handover.',
        proposed_difference:'Check availability before asking.', outcome_measure:'Time to confirm coverage.', basis:'hypothesis'}};
    const selected = {id:'concept-two', app_id:'notes', build_family:'concept', build_key:'concept', version_number:2,
      lifecycle_status:'current', source_chat_id:'chat-two', source_workflow:'ValueEngine',
      commit_metadata:{metadata:{summary_payload:concept}}};
    const earlier = {...selected, id:'concept-one', version_number:1, lifecycle_status:'superseded',source_chat_id:'chat-one',
      commit_metadata:{metadata:{summary_payload:{...concept, review_id:'review-one',value_proposition:'Another idea',
        opportunity_review:undefined, comparison:undefined, validation_plan:undefined}}}};
    const payload = {workflow_name:'ValueEngine', component_type:'ConceptBlueprint', app_id:'notes', review_id:'review-two',
      artifact_version_id:'concept-two', chat_id:'chat-two',build_registry_id:'registry', blueprint:concept,
      actions:[{id:'approve',label:'Approve Concept',approved:true},{id:'request_changes',label:'Request Changes',approved:false}]};
    const notes = []
    const writes = []
    let wrongChat = false
    for (const extension of [false, true]) {
      const page = await browser.newPage({viewport:{width:390,height:844}});
      const errors = []
      page.on('pageerror', err => errors.push(err.message))
      page.setDefaultTimeout(5000);
      await page.addInitScript(({payload,extension}) => {
        window.testPayload = payload; window.decisions = []; window.testExtension = extension;
      }, {payload, extension});
      await page.route('**/api/**', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.pathname === '/api/studio/build/history') return route.fulfill({json:{app_id:'notes',artifact_versions:[earlier,selected]}})
        if (url.pathname === '/api/studio/build/dashboard-link') {
          assert.equal(url.searchParams.get('chat_id'),'chat-two')
          return route.fulfill({json:{path:'/apps/selected/overview'}})
        }
        const version = url.pathname.includes('concept-one') ? earlier : selected
        const current = version === selected
        if (url.pathname.endsWith('/peer-invites')) {
          assert.equal(request.postDataJSON().question,'What would you add to your current roster?')
          return route.fulfill({json:{token:'Q'.repeat(43),expires_at:'2027-01-01T00:00:00Z'}})
        }
        if (url.pathname.endsWith('/peer-invites/revoke')) {
          assert.deepEqual(request.postDataJSON(),{token:'Q'.repeat(43)})
          return route.fulfill({json:{success:true}})
        }
        if (url.pathname.endsWith('/observations')) {
          if (request.method() === 'POST') {
            const entry = request.postDataJSON()
            writes.push(entry)
            notes.push({...entry, artifact_version_id:version.id,recorded_at:'2026-12-01T14:00:00Z'})
          }
          return route.fulfill({json:{dashboard_app_id:'selected',host_app_id:'studio-host',target_app_id:'notes',build_registry_id:'registry',
            build_id:'build',owner_user_id:'owner',chat_id:wrongChat?'unrelated':version.source_chat_id,artifact_version_id:version.id,
            review_id:version.commit_metadata.metadata.summary_payload.review_id,concept:version.commit_metadata.metadata.summary_payload,
            can_record:current,observations:current?notes:[],next_step:notes.length?'reconsider':'run_test'}})
        }
        if (url.pathname.endsWith('/'+version.id)) return route.fulfill({json:{dashboard_app_id:'selected',artifact_version:version}})
        throw Error('Unexpected request '+url.pathname)
      })
      try {
        const panel = base + '/apps/selected/value-engine'
        await page.goto(panel)
        const observation = page.getByLabel('What did you observe?')
        await expect(observation).toBeVisible()
        await expect(page.getByRole('region',{name:'Compare existing solutions'})).toContainText('Time to confirm coverage.')
        const swot = page.locator('details').filter({has:page.getByText('SWOT analysis',{exact:true})})
        await swot.locator('summary').click()
        await expect(swot).toContainText(plan.assumption)
        await expect(swot).toContainText(concept.opportunity_review.unmet_need)
        await expect(swot).not.toContainText('A coordinator might prefer text.')
        await page.getByText('Market research used for this draft').click()
        await expect(page.getByText('Test both workflows.')).toBeVisible()
        await expect(page.getByRole('link',{name:'example.test'})).toHaveAttribute('href', 'https://example.test/roster')
        const explore = page.getByRole('button', {name:'Explore idea'})
        if (!extension) {
          await expect(explore).toHaveCount(0)
          await expect(page.getByRole('heading',{name:'Would this feature improve the current experience?'})).toBeVisible()
          await page.getByText('Simulated peer perspectives').click()
          await expect(page.getByText('A coordinator might prefer text.')).toBeVisible()
          await page.getByText('Similar apps and workarounds').click()
          await expect(page.getByText('Find a volunteer quickly.')).toBeVisible()
          await page.getByText('Ask a real peer').click()
          await page.getByLabel('Question for a peer').fill('What would you add to your current roster?')
          await page.getByRole('button',{name:'Create one-time link'}).click()
          await expect(page.getByLabel('Private response link')).toHaveValue(base+'/peer-review#'+'Q'.repeat(43))
          await page.getByRole('button',{name:'Close link'}).click()
          await expect(page.getByText('Link closed.')).toBeVisible()
          notes.push({kind:'peer_reply',question:'What would you add?',id:'peer-a',observation:'Find qualified cover.'})
          await page.getByRole('button',{name:'Check for replies'}).click()
          await expect(page.getByRole('region',{name:'Peer responses'})).toContainText('Find qualified cover.')
          notes.pop()
          await page.getByRole('button',{name:'Check for replies'}).click()
          await expect(page.getByRole('region',{name:'Peer responses'})).toHaveCount(0)
          await expect(page.getByText(/Try the same task both ways/)).toBeVisible()
          await page.getByLabel('How did it compare?', { exact: false }).selectOption('reconsider')
          await observation.fill('Three out of five finished.')
          await page.getByRole('button',{name:'Save observation'}).evaluate(button=>{button.click();button.click()})
          await expect(observation).toHaveValue('')
          await page.reload()
          await expect(page.getByText('Three out of five finished.')).toBeVisible()
          assert.equal(writes.length,1)
          assert.equal(writes[0].review_id,'review-two')
          assert.equal(writes[0].assessment,'reconsider')
          await expect(page.getByText(/Keep the current approach/)).toBeVisible()
          await expect(page.getByText(/Your assessment · The current approach/)).toBeVisible()
          continue
        }
        await page.getByLabel('Saved concepts').selectOption('concept-one')
        await expect(page.getByText('Another idea')).toBeVisible()
        await expect(swot.locator('dt').first()).toBeHidden()
        await swot.locator('summary').click()
        await expect(swot).not.toContainText(plan.assumption)
        await expect(swot).not.toContainText(concept.opportunity_review.unmet_need)
        await expect(page.getByText('Three out of five finished.')).toHaveCount(0)
        await expect(observation).toHaveCount(0)
        await page.getByLabel('Saved concepts').selectOption('concept-two')
        await observation.fill('One changed their mind.')
        await explore.click()
        await expect(page).toHaveURL(/workflow=ValueEngine&chat_id=chat-two&app_id=studio-host/)
        await expect(observation).toHaveValue('One changed their mind.')
        await page.getByText('Request changes',{exact:true}).click()
        const feedback = page.getByLabel('Requested changes')
        await feedback.fill('Try the weekend shift.')
        await page.evaluate(()=>{window.originalArtifact=document.querySelector('article')})
        await explore.focus()
        await page.keyboard.press('Enter')
        await expect(page.getByText('Evidence for Coordinators')).toBeVisible()
        await page.evaluate(()=>window.reconnect())
        await expect(page.getByText('Keep my idea private')).toBeVisible()
        assert.deepEqual(await page.evaluate(()=>[window.originalArtifact===document.querySelector('article'),window.extension.surface,
          window.extension.chatId,window.extension.artifactVersionId,window.extension.reviewDraft,window.extension.observationDraft,
          window.extension.observations.length,window.decisions.length]),
        [true,'artifact','chat-two','concept-two','Try the weekend shift.','One changed their mind.',1,0])
        await page.reload()
        await expect(feedback).toBeVisible()
        await expect(feedback).toHaveValue('Try the weekend shift.')
        await expect(observation).toHaveValue('One changed their mind.')
        wrongChat = true
        await page.reload()
        await expect(page.getByRole('alert')).toBeVisible()
        await expect(explore).toHaveCount(0)
        await expect(observation).toHaveCount(0)
        await expect(feedback).toHaveValue('')
        assert.equal(writes.length,1)
        assert.deepEqual(errors,[])
      } finally { await page.close() }
    }
  })
  await t.test('My Apps starts its registered draft only after an explicit model choice', async () => {
    const page = await browser.newPage();
    try {
      posts.length = 0;
      await page.goto(base + '/apps');
      await chooseOpenAIForStart(page, page.getByRole('button', { name: 'Start build' }));
      await expect(page).toHaveURL(/chat_id=draft-chat/);
      assert.equal(posts.length, 1);
      assert.equal(posts[0].body.workflow_id, 'ValueEngine');
      assert.equal(posts[0].body.build_registry_id, 'draft-registry');
      assert.equal(posts[0].body.refinement_model, 'openai');
    } finally { await page.close(); }
  });
  assert.ok(auth.every(value => ['Bearer fixture-token', 'Bearer foreign-token'].includes(value)));
  assert.ok(auth.includes('Bearer foreign-token'));
});
