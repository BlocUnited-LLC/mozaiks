import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';
import YAML from 'yaml';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);
const component = path.join(root, 'factory_app/workflows/ValueEngine/ui/ValueEngine/components/ConceptBlueprint.js');

test('Value Engine recommendations reflect intent, selected research and current owner evidence', async () => {
  const compiled = await build({
    entryPoints: [path.join(path.dirname(component), 'ValueRecommendation.jsx')],
    bundle: true, write: false, platform: 'node', format: 'cjs', jsx: 'automatic', external: ['react/jsx-runtime'],
  });
  const module = { exports: {} };
  new Function('module', 'exports', 'require', compiled.outputFiles[0].text)(module, module.exports, createRequire(import.meta.url));
  const recommendation = module.exports.default;
  const review = {decision_focus: 'feature', task: 'Schedule a repair', switching_reason: 'Avoid a second visit.',
    peer_question: 'Where did you get stuck?', next_check: 'Count the trips.', unmet_need: 'Too many visits.'};
  const concept = {opportunity_review: review, comparison: {basis: 'owner_report', current_approach: 'Phone',
    proposed_difference: 'Show available parts.'}, validation_plan: {success_criteria: 'One visit.'}};
  const show = (scope, patch, options) => renderToStaticMarkup(createElement(recommendation, {
    concept: {...concept, ...patch}, scope, ...options,
  }));
  for (const [focus, heading] of [['new_app', 'reason to switch'], ['existing_app', 'current app'], ['feature', 'before adding it']]) {
    const markup = show(null, {opportunity_review: {...review, decision_focus: focus}});
    assert.ok(markup.includes(heading) && markup.includes(review.next_check) && markup.includes(review.switching_reason));
  }
  const selected = decision => ({market_evidence: {market_decision: {decision, baseline: 'Parts book'}}});
  assert.match(show(null, selected('try_existing')), /Try Parts book first/);
  assert.match(show(null, selected('compare')), /Compare with Parts book/);
  assert.match(show(null, selected('verify')), /Where did you get stuck/);
  assert.doesNotMatch(show(null, {market_evidence: {summary: 'Try Parts book first'}}), /Parts book/);
  assert.match(show(null, {comparison: {basis: 'hypothesis'}}), /Possible gap/);
  assert.match(show(null, {comparison: {basis: 'app_context', current_approach: 'Parts lookup'}, unique_differentiators: []}), /Try the current app first/);
  assert.match(show(null, {unique_differentiators: []}), /Try the existing approach first/);
  assert.match(show(null, {validation_plan: {reconsideration_criteria: 'More return trips.'}}), /More return trips/);
  assert.match(show(null, null, {compact: true}), /<summary[^>]*>Recommendation/);
  assert.equal(show(null, null, {historical: true}), '');
  assert.equal(show({can_record: false, next_step: 'supported'}), '');
  const scope = {can_record: true, next_step: 'supported', benchmark_protocol_id: 'current'};
  const missed = {benchmark_result: {protocol_id: 'current', target: 'missed', correct: true}};
  assert.match(show({...scope, observations: [missed]}), /Recheck the missed target/);
  assert.match(show({...scope, observations: [{benchmark_result: {...missed.benchmark_result, correct: false}}]}), /Fix the failed task/);
  assert.match(show({...scope, observations: [{...missed, kind: 'peer_reply'}, {benchmark_result: {...missed.benchmark_result, protocol_id: 'old'}}]}), /Worth pursuing/);
  for (const [next_step, expected] of [['reconsider', 'Keep the current approach'], ['mixed', 'observations disagree'],
      ['inconclusive', 'still unclear'], ['interpret', 'observations to assess'], ['supported', 'Show available parts']]) {
    assert.ok(show({...scope, next_step}, selected('try_existing')).includes(expected));
  }

  const criteria = Object.freeze({
    success_criteria: 'At least four of five editors spot both changes in the trial, and the checklist produces at least one incorrect result.',
    reconsideration_criteria: 'The checklist lets at least four of five editors spot both changes, or the trial omits a document.',
  });
  const compare = (patch, state = null, options) => show(state, {validation_plan: {...criteria, ...patch}}, options);
  assert.match(compare(), /both approaches succeed in 4 of 5/);
  assert.match(compare({}, null, {compact: true}), /Check the test criteria.*<summary/);
  assert.match(compare({}, scope), /Worth pursuing/);
  assert.match(compare({}, {...scope, observations: [missed]}), /Recheck the missed target/);
  assert.equal(compare({}, null, {historical: true}), '');
  assert.match(compare({
    success_criteria: 'At least 7 out of 10 clerks find the order using search and the log shows at least 2 errors.',
    reconsideration_criteria: 'The log helps at least 7/10 clerks find the order.',
  }), /both approaches succeed in 7 of 10/);
  for (const change of [
    {success_criteria: criteria.success_criteria.replace('one incorrect', 'two incorrect')},
    {success_criteria: criteria.success_criteria.replace('one incorrect', 'one correct')},
    {success_criteria: criteria.success_criteria.replace('incorrect result', 'error more than the trial')},
    {success_criteria: criteria.success_criteria.replace('incorrect result', 'error per editor')},
    {success_criteria: criteria.success_criteria.replace('in the trial', 'faster than with the checklist')},
    {success_criteria: criteria.success_criteria.replace('the checklist', 'the summary')},
    {success_criteria: criteria.success_criteria.replace('at least one', 'at most one')},
    {reconsideration_criteria: criteria.reconsideration_criteria.replace('of five', 'of six')},
    {reconsideration_criteria: criteria.reconsideration_criteria.replace('spot both changes', 'spot no changes')},
    {reconsideration_criteria: criteria.reconsideration_criteria.replace('at least', 'fewer than')},
  ]) assert.doesNotMatch(compare(change), /Check the test criteria/);
});

test('benchmark suggestions require opt-in and measurements stay on the approved protocol', async () => {
  const compiled = await build({
    entryPoints: [path.join(path.dirname(component), 'ConceptBenchmark.jsx')],
    bundle: true, write: false, platform: 'node', format: 'cjs', jsx: 'automatic', external: ['react/jsx-runtime'],
  });
  const module = { exports: {} };
  new Function('module', 'exports', 'require', compiled.outputFiles[0].text)(module, module.exports, createRequire(import.meta.url));
  const { BenchmarkEditor, benchmarkSpec, ownerMeasurement, OwnerResult } = module.exports;
  const suggestion = {task: 'Find a caller', metric: 'seconds', max_value: 10, fixture: 'Two names'};
  const blueprint = {market_evidence: {benchmark_suggestion: suggestion}};
  const initial = renderToStaticMarkup(createElement(BenchmarkEditor, {blueprint}));
  assert.match(initial, /Include the suggested benchmark/);
  assert.doesNotMatch(initial, /checked|Task to compare/);
  assert.equal(benchmarkSpec(undefined), null);
  const chosen = {enabled: true, task: suggestion.task, fixture: suggestion.fixture, metric: suggestion.metric, limit: '0'};
  assert.deepEqual(benchmarkSpec(chosen), {...suggestion, schema_version: 'mozaiks.benchmark.v1', max_value: 0});
  for (const limit of ['', '-1', '1.2', '1000001']) assert.equal(benchmarkSpec({...chosen, limit}), null);
  assert.equal(benchmarkSpec({...chosen, enabled: false}), null);
  const bound = {...chosen, metric: 'actions', automatic: true, journey: 'customers-search'};
  const preview = renderToStaticMarkup(createElement(BenchmarkEditor, {blueprint, draft: {...bound, preview: '@unique-search'}, onChange() {}}));
  assert.match(preview, /It measures only the selected step/);
  assert.equal(benchmarkSpec({...bound, journey: 'customers-list'}), null);
  assert.equal(benchmarkSpec(bound).fixture, 'mozaiks.record-pair.v1');
  for (const preview of ['@unique-create', '@unique-edit', '@unique-search']) {
    assert.equal(benchmarkSpec({...bound, preview}).journey_id, preview);
  }
  const draft = {correct: 'no', value: '4', protocol_id: 'selected'};
  assert.equal(ownerMeasurement(draft, 'old'), null);
  assert.equal(ownerMeasurement({...draft, correct: ''}, 'selected'), null);
  assert.deepEqual(ownerMeasurement(draft, 'selected'), {protocol_id: 'selected', value: 4, correct: false});
  const result = renderToStaticMarkup(createElement(OwnerResult, {result: {metric: 'actions', value: 4, correct: false, target: 'missed'}}));
  assert.match(result, /Your measurement/);
  assert.match(result, /Task did not finish correctly/);
});

test('concept review stays concise and preserves declared review actions on desktop and mobile', async (t) => {
  const tools = YAML.parse(await fs.readFile(path.join(root, 'factory_app/workflows/ValueEngine/tools.yaml'), 'utf8'));
  const contract = tools.tools.find((tool) => tool.function === 'save_value_manifest').ui_contract;
  const entry = `
    import React, { useState } from 'react';
    import { createRoot } from 'react-dom/client';
    import ConceptBlueprint from ${JSON.stringify(component)};
    import { submitToolCallResponse } from ${JSON.stringify(path.join(root, 'chat-ui/src/adapters/uiToolResponse.js'))};
    window.submissions = [];
    function Fixture() {
      const [draft, setDraft] = useState(1);
      const [result, setResult] = useState(null);
      const [reject, setReject] = useState(false);
      const [actions, setActions] = useState(null);
      window.setReviewActions = setActions;
      const payload = { title: 'Concept Blueprint: Customer Ledger', app_id: 'customer-ledger',
        review_id: 'review-' + draft, concept_overview: 'A private customer tracker for independent service businesses. ' +
          'Customer records, notes, and search work together to make day-to-day follow-up easier. '.repeat(8),
        blueprint: {app_name: 'Customer Ledger', value_proposition: 'Customer records in one place',
          ...(draft === 2 ? {market_evidence: {benchmark_suggestion: {
            task: 'Find the caller', metric: 'actions', max_value: 6, fixture: 'Two customer names',
          }}} : {}),
          target_user: 'Independent service businesses', mvp_scope: {core_features: ['List, add, and edit customers',
            'Search and status filters', 'Private customer notes', 'Follow-up reminders', 'Export customer records'],
            deferred_features: ['Shared team workspaces']}, unique_differentiators: ['Simple daily follow-up'],
          brand_intent: {style_summary: 'Clear, practical, and accessible', appearance_hint: 'Light',
            brand_keywords: ['Calm', 'Trustworthy'], experience_goals: ['Find a customer quickly']},
          app_ui_requirements: ['Responsive customer list and edit form'], capability_pack_hints: ['crm-pack'],
          agentic_capabilities: ['No AI workflows required']},
        api_endpoints: [{method: 'GET', path: '/api/customers', description: 'List customers'},
          {method: 'POST', path: '/api/customers/customer-records/export-with-a-deliberately-long-path', description: 'Export records'}],
        ...(actions ? {actions} : {}),
        ui_contract: ${JSON.stringify(contract)}};
      return <main style={{maxWidth: 640, margin: '0 auto', padding: 12}}>
        <button onClick={() => {setDraft(draft + 1); setResult(null);}}>Next draft</button>
        <label><input type="checkbox" checked={reject} onChange={(event) => setReject(event.target.checked)} />Reject response</label>
        <ConceptBlueprint payload={payload} toolCallId={'tool-' + draft} sourceWorkflowName="ValueEngine"
          onResponse={async (value) => {
            window.submissions.push(value);
            if (window.holdReview) await new Promise(resolve => {window.finishReview = resolve;});
            if (window.staleReview) return submitToolCallResponse('stale-event', value, {
              fetchImpl: async () => ({ok: false, status: 404}),
            });
            if (reject) throw Error('Simulated transport failure');
            setResult(value);
          }} />
        <output aria-label="Review response">{result ? JSON.stringify(result) : ''}</output>
      </main>;
    }
    createRoot(document.getElementById('root')).render(<Fixture />);
  `;
  const bundle = await build({
    stdin: {contents: entry, resolveDir: shell, loader: 'jsx'}, bundle: true, write: false,
    jsx: 'automatic', loader: {'.js': 'jsx', '.png': 'dataurl'}, nodePaths: [path.join(shell, 'node_modules')],
    alias: {'@mozaiks/chat-ui': path.join(root, 'chat-ui/src')},
  });
  const styles = await postcss([tailwindcss()]).process(
    (await fs.readFile(path.join(shell, 'styles.css'), 'utf8')) + `\n@source "${component.replaceAll('\\', '/')}";`,
    {from: path.join(shell, 'styles.css')},
  );
  const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
    <style>${styles.css}
      :root {--mz-background:0 0% 100%;--mz-foreground:0 0% 10%;--mz-card:0 0% 100%;--mz-border:0 0% 80%;
        --mz-primary:170 80% 25%;--mz-primary-foreground:0 0% 100%;--mz-muted:0 0% 96%;--mz-muted-foreground:0 0% 35%;
        --mz-destructive:0 80% 40%;--mz-radius:8px;--mz-font-sans:Arial;--mz-font-heading:Arial;
        --color-text-primary:#1a1a1a;--color-primary-light:#0d7666;}
    </style></head><body><div id="root"></div><script src="/fixture.js"></script></body></html>`;
  const server = http.createServer((req, res) => {
    const script = req.url === '/fixture.js';
    res.setHeader('Content-Type', script ? 'text/javascript' : 'text/html');
    res.end(script ? bundle.outputFiles[0].text : html);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const browser = await chromium.launch({headless: true});
  t.after(() => browser.close());
  const screenshots = path.join(shell, 'test-results/concept-review');
  await fs.mkdir(screenshots, {recursive: true});
  for (const viewport of [{width: 1440, height: 900}, {width: 390, height: 844}]) {
    const page = await browser.newPage({viewport});
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    const approve = page.getByRole('button', {name: 'Approve Concept', exact: true});
    await expect(approve).toBeVisible();
    assert.deepEqual(errors, []);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    const heading = await page.getByRole('heading', {name: 'Customer Ledger', exact: true}).boundingBox();
    const benefit = page.locator('article header').getByText('Customer records in one place', {exact: true});
    const valueProp = await benefit.boundingBox();
    const approvalBox = await approve.boundingBox();
    assert.ok(heading.y + heading.height <= valueProp.y);
    assert.ok(approvalBox.y + approvalBox.height < viewport.height, 'approval must be available without scrolling');
    assert.ok(approvalBox.y < 240, 'approval should stay near the top even with a long overview');
    await expect(approve).toHaveCount(1);
    await expect(page.getByRole('region', {name: 'Core features'}).getByRole('listitem')).toHaveCount(3);
    await expect(page.getByText('2 more in Product details below.', {exact: true})).toBeVisible();
    for (const title of ['Product details', 'Design details', 'Technical details']) {
      await expect(page.locator('details').filter({has: page.locator('summary', {hasText: title})})).not.toHaveAttribute('open');
    }
    for (const text of ['customer-ledger', 'tool-1', 'ValueEngine', 'crm-pack', '/api/customers']) {
      await expect(page.getByText(text, {exact: true})).toBeHidden();
    }
    await page.screenshot({path: path.join(screenshots, `${viewport.width}.png`), fullPage: true});

    await page.getByText('Product details', {exact: true}).click();
    await expect(page.getByText('Follow-up reminders', {exact: true})).toBeVisible();
    await expect(page.getByText('Shared team workspaces', {exact: true})).toBeVisible();
    await page.getByText('Product details', {exact: true}).click();
    await page.getByText('Design details', {exact: true}).click();
    await expect(page.getByText('Find a customer quickly', {exact: true})).toBeVisible();
    await expect(page.getByText('Responsive customer list and edit form', {exact: true})).toBeVisible();
    await page.getByText('Design details', {exact: true}).click();
    const technical = page.getByText('Technical details', {exact: true});
    await technical.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByText('customer-ledger', {exact: true})).toBeVisible();
    await expect(page.getByText('/api/customers', {exact: true})).toBeVisible();
    await expect(page.getByRole('row')).toHaveCount(3);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.keyboard.press('Enter');
    await page.getByText('Request changes', {exact: true}).click();
    const requestChanges = page.getByRole('button', {name: 'Request Changes', exact: true});
    await expect(requestChanges).toBeDisabled();
    await page.getByLabel('Requested changes').fill('   ');
    await expect(requestChanges).toBeDisabled();
    assert.equal(await page.evaluate(() => window.submissions.length), 0);
    await expect(approve).toBeEnabled();
    await page.getByLabel('Requested changes').fill('Add status filtering.');
    await page.getByLabel('Set a benchmark for this concept').check();
    await expect(approve).toBeDisabled();
    await expect(requestChanges).toBeEnabled();
    await page.evaluate(() => {window.holdReview = true;});
    await page.getByRole('button', {name: 'Request Changes', exact: true}).click();
    await expect(approve).toBeDisabled();
    await expect(page.getByRole('button', {name: 'Request Changes', exact: true})).toBeDisabled();
    assert.equal(await page.evaluate(() => window.submissions.length), 1);
    await page.evaluate(() => {window.holdReview = false; window.finishReview();});
    await page.getByRole('status').filter({hasText: 'Updating your concept…'}).waitFor();
    assert.deepEqual(JSON.parse(await page.getByLabel('Review response').textContent()), {
      action: 'request_changes', approved: false, review_id: 'review-1', rationale: 'Add status filtering.',
    });
    assert.equal(await page.getByRole('button', {name: 'Approve Concept', exact: true}).count(), 0);
    await page.getByRole('button', {name: 'Next draft', exact: true}).click();
    assert.equal(await page.getByLabel('Requested changes').inputValue(), '');
    const selectBenchmark = page.getByLabel('Include the suggested benchmark');
    await expect(selectBenchmark).not.toBeChecked();
    await selectBenchmark.check();
    await expect(page.getByLabel('Task to compare')).toHaveValue('Find the caller');
    const automatic = page.getByLabel('Count actions in a Factory preview');
    await automatic.check();
    await page.getByLabel('What should Factory check?').selectOption('@unique-search');
    await expect(page.getByText(/It measures only the selected step/)).toBeVisible();
    await automatic.uncheck();
    await page.getByLabel('Maximum allowed').fill('4');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.getByLabel('Reject response').check();
    await page.getByRole('button', {name: 'Approve Concept', exact: true}).click();
    await expect(page.getByRole('alert')).toHaveText('The review could not be submitted.');
    await page.getByLabel('Reject response').uncheck();
    await page.getByRole('button', {name: 'Approve Concept', exact: true}).click();
    await page.getByRole('status').filter({hasText: 'Concept approved.'}).waitFor();
    assert.equal(JSON.parse(await page.getByLabel('Review response').textContent()).review_id, 'review-2');
    assert.deepEqual(JSON.parse(await page.getByLabel('Review response').textContent()).benchmark, {
      schema_version: 'mozaiks.benchmark.v1', task: 'Find the caller', fixture: 'Two customer names', metric: 'actions', max_value: 4,
    });
    await expect(page.getByRole('region', {name: 'Approved benchmark'})).toContainText('4 maximum');
    await page.getByRole('button', {name: 'Next draft', exact: true}).click();
    await page.getByRole('button', {name: 'Stop this run', exact: true}).click();
    await expect(page.getByRole('status').filter({hasText: 'Concept not approved.'})).toHaveText('Concept not approved. This run will not continue.');
    assert.deepEqual(JSON.parse(await page.getByLabel('Review response').textContent()), {
      action: 'cancel', approved: false, review_id: 'review-3', rationale: '',
    });
    await page.getByRole('button', {name: 'Next draft', exact: true}).click();
    await page.evaluate(() => {window.staleReview = true;});
    await approve.click();
    await expect(page.getByRole('alert')).toHaveText('The server did not confirm your decision. Check this chat for the outcome. If this review is no longer active and work remains, send a message in this chat to resume with a fresh review.');
    await expect(page.getByRole('status').filter({hasText: 'Concept approved.'})).toHaveCount(0);
    await expect(approve).toBeEnabled();
    await page.evaluate(() => {window.staleReview = false;});
    await page.evaluate(() => window.setReviewActions([{id: 'request_changes', label: 'Send feedback', approved: false}]));
    await expect(approve).toHaveCount(0);
    await expect(page.getByRole('button', {name: 'Stop this run', exact: true})).toHaveCount(0);
    await page.getByText('Request changes', {exact: true}).click();
    await expect(page.getByRole('button', {name: 'Send feedback', exact: true})).toBeVisible();
    assert.deepEqual(errors, []);
    await page.close();
  }
});

test('subscription review keeps a no-billing decision compact and preserves paid approval', async (t) => {
  const review = path.join(root, 'factory_app/workflows/SubscriptionContractDesigner/ui/SubscriptionContractDesigner/SubscriptionContractReview.jsx');
  const bundle = await build({
    stdin: {resolveDir: shell, loader: 'jsx', contents: `
      import React from 'react';
      import { createRoot } from 'react-dom/client';
      import SubscriptionContractReview from ${JSON.stringify(review)};
      window.submissions = [];
      const query = new URLSearchParams(location.search);
      const paid = query.has('paid') || query.has('metered');
      const customerAiUsage = query.has('metered') ? {wallet_label: 'Quiet Focus credits'} : undefined;
      const root = createRoot(document.getElementById('root'));
      const render = (usage, revision = 0) => root.render(
        <main style={{maxWidth: 640, margin: '0 auto', padding: 12}}>
          <SubscriptionContractReview key={revision} payload={{app_name: 'Quiet Focus', contract_required: paid, customer_ai_usage: usage,
            rationale: 'The approved app scope has no billing or paid feature requirements.',
            plans: paid ? [{plan_id: 'pro', label: 'Pro', description: 'Paid access',
              price: {amount_cents: 1800, currency: 'usd', interval: 'month', display: 'Member rate'}}] : [],
            validation_notes: ['No config/subscriptions.yaml will be generated.'],
            forbidden_outputs: ['Do not add billing facades or token wallets.']}}
            onResponse={value => {
              window.submissions.push(value);
              if (query.has('delayed')) return new Promise((resolve, reject) => {
                window.accept = () => resolve(true);
                window.refuse = () => reject(new Error('Inactive review'));
              });
              if (value.customer_ai_usage_choice === 'included') render(undefined, 1);
              return true;
            }} />
        </main>
      );
      render(customerAiUsage);
    `},
    bundle: true, write: false, jsx: 'automatic', loader: {'.js': 'jsx', '.png': 'dataurl'},
    nodePaths: [path.join(shell, 'node_modules')],
    alias: {'@mozaiks/chat-ui': path.join(root, 'chat-ui/src')},
  });
  const styles = await postcss([tailwindcss()]).process(
    (await fs.readFile(path.join(shell, 'styles.css'), 'utf8')) + `\n@source "${review.replaceAll('\\', '/')}";`,
    {from: path.join(shell, 'styles.css')},
  );
  const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
    <style>${styles.css}
      :root {--mz-background:0 0% 100%;--mz-foreground:0 0% 10%;--mz-card:0 0% 100%;--mz-border:0 0% 80%;
        --mz-primary:170 80% 25%;--mz-primary-foreground:0 0% 100%;--mz-muted:0 0% 96%;--mz-muted-foreground:0 0% 35%;
        --mz-radius:8px;--mz-font-sans:Arial;--mz-font-heading:Arial;}
    </style></head><body><div id="root"></div><script src="/fixture.js"></script></body></html>`;
  const server = http.createServer((req, res) => {
    const script = req.url === '/fixture.js';
    res.setHeader('Content-Type', script ? 'text/javascript' : 'text/html');
    res.end(script ? bundle.outputFiles[0].text : html);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const browser = await chromium.launch({headless: true});
  t.after(() => browser.close());
  const url = `http://127.0.0.1:${server.address().port}`;
  const screenshots = path.join(shell, 'test-results/subscription-review');
  await fs.mkdir(screenshots, {recursive: true});
  for (const viewport of [{width: 1440, height: 900}, {width: 390, height: 844}]) {
    const page = await browser.newPage({viewport});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(url);
    await expect(page.getByRole('heading', {name: 'Quiet Focus', exact: true})).toBeVisible();
    await expect(page.getByRole('heading', {name: 'No subscriptions', exact: true})).toBeVisible();
    const proceed = page.getByRole('button', {name: 'Continue', exact: true});
    await expect(proceed).toBeEnabled();
    await expect(page.getByRole('checkbox')).toHaveCount(0);
    const buttonBox = await proceed.boundingBox();
    assert.ok(buttonBox.y + buttonBox.height < Math.min(viewport.height, 300), 'Continue stays near the summary');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    for (const label of ['Plans', 'Token Wallets', 'Add-Ons', 'Gated Actions']) {
      await expect(page.getByText(label, {exact: true})).toHaveCount(0);
    }
    await expect(page.getByLabel('Requested changes')).toBeHidden();
    await expect(page.getByText('The approved app scope has no billing or paid feature requirements.', {exact: true})).toBeHidden();
    await expect(page.getByText('No config/subscriptions.yaml will be generated.', {exact: true})).toBeHidden();
    await expect(page.locator('details[open]')).toHaveCount(0);
    await page.screenshot({path: path.join(screenshots, `${viewport.width}.png`), fullPage: true});
    await page.getByText('Technical details', {exact: true}).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByText('No config/subscriptions.yaml will be generated.', {exact: true})).toBeVisible();
    await expect(page.getByText('Do not add billing facades or token wallets.', {exact: true})).toBeVisible();
    await proceed.click();
    await expect(page.getByTestId('confirm-subscription-contract-cta')).toBeDisabled();
    assert.deepEqual(await page.evaluate(() => window.submissions), [
      {action: 'confirm', approved: true, status: 'approved'},
    ]);

    await page.reload();
    await page.getByText('Request changes', {exact: true}).click();
    const changes = page.getByTestId('request-subscription-contract-changes-cta');
    await expect(changes).toBeDisabled();
    await page.getByLabel('Requested changes').fill('  Include a paid team plan.  ');
    await changes.click();
    assert.deepEqual(await page.evaluate(() => window.submissions), [
      {action: 'request_changes', approved: false, status: 'changes_requested', requested_changes: 'Include a paid team plan.'},
    ]);

    await page.goto(`${url}?paid`);
    await expect(page.getByRole('heading', {name: 'Customer AI usage', exact: true})).toHaveCount(0);
    await expect(page.getByRole('heading', {name: 'Pro', exact: true})).toBeVisible();
    await expect(page.getByText('Recurring price: USD 18.00 / month', {exact: true})).toBeVisible();
    await expect(page.getByText('Customer-facing label: Member rate', {exact: true})).toBeVisible();
    const confirm = page.getByTestId('confirm-subscription-contract-cta');
    await expect(confirm).toBeDisabled();
    await page.getByTestId('confirm-subscription-contract-checkbox').check();
    await expect(confirm).toBeEnabled();
    await confirm.click();
    assert.deepEqual(await page.evaluate(() => window.submissions), [
      {action: 'confirm', approved: true, status: 'approved'},
    ]);
    await expect(changes).toBeDisabled();
    await page.goto(`${url}?paid&delayed`);
    await page.getByLabel('Requested changes').fill('Keep the free plan');
    await page.getByTestId('confirm-subscription-contract-checkbox').check();
    await expect(changes).toBeEnabled();
    await confirm.click();
    await expect(confirm).toBeDisabled();
    await expect(changes).toBeDisabled();
    await expect(confirm).not.toHaveText('Confirmed');
    await page.evaluate(() => window.refuse());
    await expect(page.getByRole('alert')).toContainText('could not confirm');
    await expect(page.getByLabel('Requested changes')).toHaveValue('Keep the free plan');
    await expect(confirm).toBeEnabled();
    await changes.click();
    await expect(confirm).toBeDisabled();
    await expect(changes).toBeDisabled();
    await page.evaluate(() => window.accept());
    await expect(changes).toHaveText('Changes Requested');
    await expect(confirm).toBeDisabled();
    assert.deepEqual(await page.evaluate(() => window.submissions.map(item => item.action)), ['confirm', 'request_changes']);
    await page.goto(`${url}?metered`);
    await expect(page.getByRole('heading', {name: 'Customer AI usage', exact: true})).toBeVisible();
    await page.getByTestId('confirm-subscription-contract-checkbox').check();
    await expect(confirm).toBeDisabled();
    await page.getByRole('checkbox', {name: 'Use Quiet Focus credits for metered AI usage'}).check();
    await confirm.click();
    assert.deepEqual(await page.evaluate(() => window.submissions), [
      {action: 'confirm', approved: true, status: 'approved', customer_ai_usage_choice: 'metered'},
    ]);
    await page.reload();
    await page.getByRole('button', {name: 'Request included AI usage'}).click();
    const [included] = await page.evaluate(() => window.submissions);
    assert.equal(included.customer_ai_usage_choice, 'included');
    assert.equal(included.approved, false);
    await expect(page.getByRole('heading', {name: 'Customer AI usage', exact: true})).toHaveCount(0);
    await expect(page.getByText('Recurring price: USD 18.00 / month', {exact: true})).toBeVisible();
    await expect(confirm).toBeDisabled();
    await page.getByTestId('confirm-subscription-contract-checkbox').check();
    await confirm.click();
    assert.deepEqual(await page.evaluate(() => window.submissions[1]), {
      action: 'confirm', approved: true, status: 'approved',
    });
    assert.deepEqual(errors, []);
    await page.close();
  }
});

test('task batch status explains actual counts without claiming the app is ready', async (t) => {
  const component = path.join(root, 'chat-ui/src/core/ui/SystemStatusCard.js');
  const bundle = await build({
    stdin: {resolveDir: shell, loader: 'jsx', contents: `
      import React, {useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import SystemStatusCard from ${JSON.stringify(component)};
      function Fixture() {
        const [payload, setPayload] = useState({});
        window.setStatus = setPayload;
        return <SystemStatusCard payload={payload} />;
      }
      createRoot(document.getElementById('root')).render(<Fixture />);
    `},
    bundle: true, write: false, jsx: 'automatic', loader: {'.js': 'jsx'},
    nodePaths: [path.join(shell, 'node_modules')],
  });
  const server = http.createServer((req, res) => {
    res.setHeader('Content-Type', req.url === '/fixture.js' ? 'text/javascript' : 'text/html');
    res.end(req.url === '/fixture.js' ? bundle.outputFiles[0].text
      : '<!doctype html><html><body><div id="root"></div><script src="/fixture.js"></script></body></html>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const browser = await chromium.launch({headless: true});
  t.after(() => browser.close());
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => typeof window.setStatus === 'function');
  const setBatch = async (phase, counts) => {
    await page.evaluate(({phase, counts}) => window.setStatus({
      batch_id: 'document_tasks', phase, status: phase === 'completed' ? 'complete' : phase,
      agent: 'System', message: `Task batch document_tasks ${phase}.`, ...counts,
    }), {phase, counts});
  };
  await setBatch('started', {task_count: 4});
  await expect(page.getByText('Working on 4 tasks.', {exact: true})).toBeVisible();
  await expect(page.getByText('Task batch document_tasks started.', {exact: true})).toBeHidden();
  await expect(page.getByText('System', {exact: true})).toHaveCount(0);
  await expect(page.getByText('Started', {exact: true})).toHaveCount(0);
  await page.getByText('Technical details', {exact: true}).click();
  await expect(page.getByText('Task batch document_tasks started.', {exact: true})).toBeVisible();
  await page.getByText('Technical details', {exact: true}).click();
  await setBatch('completed', {task_count: 4, failure_count: 0});
  await expect(page.getByText('4 tasks completed.', {exact: true})).toBeVisible();
  await expect(page.getByText('Complete', {exact: true})).toHaveCount(0);
  assert.doesNotMatch(await page.getByRole('status').innerText(), /app.*ready|100%/i);
  for (const phase of ['partial', 'completed_with_errors']) {
    await setBatch(phase, {task_count: 4, failure_count: 1});
    await expect(page.getByText('Some tasks need attention.', {exact: true})).toBeVisible();
    await expect(page.getByText('1 of 4 tasks did not complete.', {exact: true})).toBeVisible();
  }
  await setBatch('failed', {task_count: 4});
  await expect(page.getByText('This step stopped.', {exact: true})).toBeVisible();
  await expect(page.getByText('4 tasks in this step.', {exact: true})).toBeVisible();
  await setBatch('started', {task_count: null});
  await expect(page.getByText('Working on this step.', {exact: true})).toBeVisible();
  assert.doesNotMatch(await page.getByRole('status').innerText(), /0 tasks|%|batch/i);
  await setBatch('partial', {task_count: 1, failure_count: 1});
  await expect(page.getByText('1 of 1 task did not complete.', {exact: true})).toBeVisible();

  // Ordinary status cards retain their existing message, stage, and real progress.
  await page.evaluate(() => window.setStatus({agent: 'Importer', status: 'working',
    message: 'Reading the selected file.', progress_stage: 'loading_rows', progress_percent: 25}));
  await expect(page.getByText('Importer', {exact: true})).toBeVisible();
  await expect(page.getByText('Reading the selected file.', {exact: true})).toBeVisible();
  await expect(page.getByText('Loading Rows', {exact: true})).toBeVisible();
  await expect(page.getByText('25%', {exact: true})).toBeVisible();
  await expect(page.locator('details')).toHaveCount(0);
  assert.deepEqual(errors, []);
});
