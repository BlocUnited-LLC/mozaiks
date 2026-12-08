import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';
import { captureSurface, observeWorkflowUi, reopenSavedPlan } from './surface-capture.mjs';

export const brief = [
  'Build Reading List, a signed-in app. Each reader can save books by title and read only their own books and plans.',
  'Provide one deterministic reading-plan workflow based on the selected owned books and user-supplied estimates.',
  'Show brief inline status, then save a compact plan artifact the same reader can reopen.',
  'Synthetic competitive evidence for this rehearsal: fixture A makes lists public and fixture B lacks private planning.',
  'These are test inputs, not market research. Keep native sign-in and review. No sharing, payments, deletion, external effects, or model in the generated app.',
].join(' ');

export const revision = 'Change the Add book panel heading to “Save a book” and move it above the list. Preserve owner privacy, save/read behavior, the reading-plan workflow, and all data bindings.';

const pin = '395e72f3b82de3f3f594a13cbcf86359f057f5e3';
const approvedReview = new Set(['concept', 'design_docs', 'app_review']);

export function assertFixturePreflight(receipt) {
  assert.equal(receipt.source, pin, 'Exact reviewed product source required');
  assert.equal(receipt.providerMode, 'inert', 'No real model forwarding for this rehearsal');
  for (const flag of ['isolated', 'gatewayOnly', 'previewCredentialFree', 'ownedTeardown']) {
    assert.equal(receipt[flag], true, 'Missing fixture preflight: ' + flag);
  }
  assert.equal(receipt.externalProviderPosts, 0);
}

export async function startReadingList(page, productRoot, preflight) {
  assertFixturePreflight(preflight);
  const module = pathToFileURL(resolve(productRoot, 'web_shell/live-traversal/reply-policy.js'));
  const { isWorkflowReplyRequested } = await import(module);
  await page.goto('/create');
  const start = page.getByRole('button', { name: /start build/i }).first();
  await start.waitFor({ state: 'visible', timeout: 30000 });
  const resolved = page.waitForResponse(response =>
    new URL(response.url()).pathname === '/api/transitions/resolve'
      && response.request().method() === 'POST'
      && response.request().postDataJSON()?.transition_id === 'app_type_selector',
  { timeout: 30000 });
  await start.click();
  const transition = await resolved;
  assert.equal(transition.status(), 200, 'Greenfield transition refused');
  const body = await transition.json();
  assert.equal(body.workflow_id, 'ValueEngine');
  assert.ok(body.chat_id, 'Missing baseline chat provenance');
  const status = page.getByRole('group', { name: 'Chat status' });
  await status.getByText('Reply to continue', { exact: true }).waitFor({ timeout: 30000 });
  assert(await isWorkflowReplyRequested(page));
  const composer = page.getByPlaceholder(/reply|message|ask|type/i).first();
  await composer.fill(brief);
  await composer.press('Enter');
  return body.chat_id;
}

export async function approveReviewedCard(page, gate) {
  assert(approvedReview.has(gate.kind) && gate.reviewed === true && gate.digestVerified === true);
  assert.match(gate.actionId, /^[a-z][a-z0-9_-]*$/);
  await page.getByTestId('approval-action-' + gate.actionId).click({ timeout: 30000 });
}

export async function openReadingDraftPreview(page, artifact, assertPreviewVersion) {
  assert.equal(artifact.appValidationStatus, 'passed');
  assert.ok(artifact.artifactId && artifact.appId && artifact.chatId, 'Missing saved build provenance');
  const pages = page.context().pages().length;
  await page.getByRole('button', { name: 'Start draft preview', exact: true }).click();
  const iframe = page.locator('iframe[title="Draft app preview"]');
  await iframe.waitFor({ state: 'visible', timeout: 120000 });
  await assertPreviewVersion(page, artifact.artifactId);
  assert.equal(page.context().pages().length, pages, 'Draft preview must stay in Studio');
  return iframe;
}

export function classifyPreviewRecovery(status, body) {
  if (status === null) return 'no_response';
  if (status === 401 || status === 403) return 'authorization';
  if (status === 404) return body?.detail === 'Build target not found' ? 'build_target_not_found' : 'not_found';
  if (status === 503) return 'coordination_unavailable';
  if (status !== 200) return 'unexpected_status';
  if (!Array.isArray(body?.sessions)) return 'invalid_response';
  return body.sessions.length === 0 ? 'empty' : 'sessions_present';
}

export function isReadingPreviewOrigin(url, phase) {
  return phase.startsWith('reading_') && url.protocol === 'http:' &&
    ['localhost', '127.0.0.1'].includes(url.hostname) && !url.username && !url.password &&
    Number(url.port) >= 32768;
}

export function readingPreviewFrameClass(value) {
  try {
    const url = new URL(value);
    if (isReadingPreviewOrigin(url, 'reading_preview_iframe')) {
      return url.searchParams.get('inspect') === 'login' ? 'loopback_login_inspect' : 'loopback_app';
    }
    if (url.protocol === 'chrome-error:') return 'browser_error';
    if (value === 'about:blank') return 'blank';
    if (url.pathname.includes('/protocol/openid-connect/')) return 'oidc';
  } catch {}
  return 'other';
}

async function withinReadingDeadline(operation, milliseconds) {
  let timer;
  try {
    return await Promise.race([
      Promise.resolve().then(operation),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('Reading List step exceeded its local deadline')), milliseconds);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

export async function reopenReadingWorkbench(page, saved, { subject, stage = () => {}, captureControl, captureFrameFailure } = {}) {
  assert.equal(saved.workflow, 'AppGenerator');
  for (const key of ['appId', 'chatId', 'artifactId', 'buildRegistryId']) {
    assert.match(saved[key], /^[A-Za-z0-9_-]+$/);
  }
  assert(typeof subject === 'string' && subject.length > 0, 'Expected the synthetic login subject');
  const origin = new URL(page.url());
  assert(origin.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(origin.hostname),
    'Expected an already signed-in loopback Studio page');

  stage('reading_owner_identity');
  const deadline = Date.now() + 8000;
  let ownerReady = false;
  while (!ownerReady && Date.now() < deadline) {
    ownerReady = await page.evaluate(async expected => {
      const user = await window.mozaiksAuth?.getCurrentUser?.();
      return user?.id === expected;
    }, subject);
    if (!ownerReady) await new Promise(resolve => setTimeout(resolve, 150));
  }
  assert.equal(ownerReady, true, 'Authenticated Studio subject was not ready');

  const metaPath = '/api/chats/meta/' + [saved.appId, saved.workflow, saved.chatId].join('/');
  const matchingRequest = request => {
    const url = new URL(request.url());
    return url.pathname === metaPath && url.origin === origin.origin && request.method() === 'GET';
  };
  const request = page.waitForRequest(matchingRequest, { timeout: 18000 });
  const response = page.waitForResponse(r => matchingRequest(r.request()), { timeout: 22000 });
  // Both observers start before navigation. The earlier stage owns any error.
  void request.catch(() => {});
  void response.catch(() => {});
  const params = new URLSearchParams({mode: 'workflow', app_id: saved.appId,
    workflow: saved.workflow, chat_id: saved.chatId});
  stage('reading_chat_navigation');
  const document = await page.goto(new URL('/chat?' + params, origin).href, {timeout: 12000});
  assert.equal(document?.status(), 200, 'Studio did not return a chat document');
  stage('reading_chat_metadata_request');
  await request;
  stage('reading_chat_metadata_response');
  const metadata = await response;
  assert.equal(metadata.status(), 200);
  const body = await metadata.json();
  assert.equal(body.exists, true);
  assert.equal(body.chat_id, saved.chatId);
  assert.equal(body.last_artifact?.tool_name, 'AppWorkbench');
  assert.equal(body.last_artifact?.payload?.artifact_version_id, saved.artifactId);
  assert.equal(body.last_artifact?.payload?.build_registry_id, saved.buildRegistryId);
  stage('reading_workbench_rendered');
  await page.getByTestId('app-workbench-panes').waitFor({state: 'visible', timeout: 12000});
  const targetAppId = body.last_artifact?.payload?.target_app_id;
  assert.match(targetAppId, /^[A-Za-z0-9_-]+$/);
  stage('reading_completed_review');
  const inactive = page.getByRole('region', {name: 'Inactive saved review'});
  await inactive.waitFor({state: 'visible', timeout: 8000});
  assert.equal(await inactive.getByRole('link', {name: 'Open build review'}).count(), 0);

  return openExactReadingBuild(page, saved, {targetAppId, stage, captureControl, captureFrameFailure});
}

export async function openExactReadingBuild(page, saved, {
  targetAppId, stage = () => {}, captureControl, captureFrameFailure, reviewOnly = false,
} = {}) {
  assert.match(targetAppId, /^[A-Za-z0-9_-]+$/);
  assert.match(saved.artifactId, /^[A-Za-z0-9_-]+$/);
  assert.match(saved.buildRegistryId, /^[A-Za-z0-9_-]+$/);
  const origin = new URL(page.url());
  assert(origin.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(origin.hostname));
  const bundlePath = '/api/studio/build/artifacts/' + saved.artifactId + '/bundle';
  const bundle = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === origin.origin && url.pathname === bundlePath
      && url.searchParams.get('build_registry_id') === saved.buildRegistryId;
  }, {timeout: 22000});
  void bundle.catch(() => {});
  const recovery = reviewOnly ? null : page.waitForResponse(r => {
    const url = new URL(r.url());
    return url.origin === origin.origin && url.pathname === '/api/sandbox'
      && url.searchParams.get('build_registry_id') === saved.buildRegistryId
      && r.request().method() === 'GET';
  }, {timeout: 26000}).catch(() => null);

  stage('reading_saved_build_review_direct');
  const reviewPath = '/apps/' + encodeURIComponent(targetAppId) + '/activity';
  const reviewDocument = await page.goto(new URL(reviewPath, origin).href, {timeout: 12000});
  assert.equal(reviewDocument?.status(), 200);
  assert.equal(new URL(page.url()).pathname, reviewPath);
  stage('reading_saved_build_exact_version');
  await page.getByRole('heading', {name: 'Build Review', exact: true}).waitFor({timeout: 10000});
  const version = page.getByLabel('Starting version', {exact: true});
  await version.selectOption({value: saved.artifactId}, {timeout: 10000});
  assert.equal(await version.inputValue(), saved.artifactId);
  const bundleResponse = await bundle;
  assert.equal(bundleResponse.status(), 200);
  const bundleBody = await bundleResponse.json();
  assert.equal(bundleBody.artifact_version_id, saved.artifactId);
  assert.equal(bundleBody.app_id, targetAppId);
  assert.equal(bundleBody.build_family, 'app_bundle');
  if (reviewOnly) return bundleBody;
  const lifecycle = bundleBody.review?.lifecycle_status;
  const validation = bundleBody.workbench?.app_validation_status;
  console.log(JSON.stringify({phase: 'reading_selected_preview_state',
    lifecycle: ['draft', 'current', 'stale', 'archived', 'superseded'].includes(lifecycle) ? lifecycle : 'unknown',
    validation: ['pending', 'passed', 'failed', 'skipped'].includes(validation) ? validation : 'unknown',
  }));
  const pages = page.context().pages().length;
  const start = page.getByRole('button', {name: 'Start draft preview', exact: true});
  stage('reading_preview_recovery_headers');
  const recoveryResponse = await withinReadingDeadline(() => recovery, 8500);
  const status = recoveryResponse?.status() ?? null;
  console.log(JSON.stringify({phase: 'reading_preview_recovery_headers', status}));
  assert(recoveryResponse, 'Preview recovery response was not observed');

  stage('reading_preview_recovery_body');
  const recoveryBody = await withinReadingDeadline(() => recoveryResponse.json(), 4000);
  console.log(JSON.stringify({
    phase: 'reading_preview_recovery', route: 'build_session_recovery', status,
    code: classifyPreviewRecovery(status, recoveryBody),
    hasFiles: Object.keys(bundleBody.workbench?.generated_files || {}).length > 0,
  }));

  stage('reading_preview_control_visibility');
  const retry = page.getByRole('button', {name: 'Retry preview recovery', exact: true});
  const retryStart = page.getByRole('button', {name: 'Retry draft preview', exact: true});
  await withinReadingDeadline(() => start.or(retry).or(retryStart).first().waitFor({state: 'visible', timeout: 8000}), 8500);
  const [retryVisible, startVisible, retryStartVisible] = await withinReadingDeadline(
    () => Promise.all([retry.isVisible(), start.isVisible(), retryStart.isVisible()]), 2500);
  console.log(JSON.stringify({phase: 'reading_preview_control_visibility', retryVisible, startVisible, retryStartVisible}));
  assert.equal(startVisible, true, 'Preview start unavailable after recovery observation');

  stage('reading_preview_control_enabled');
  assert.equal(await withinReadingDeadline(() => start.isEnabled(), 3500), true, 'Start draft preview is disabled');
  if (captureControl) {
    stage('reading_preview_screenshot');
    await withinReadingDeadline(() => captureControl(start), 3500).catch(() => {
      console.log(JSON.stringify({phase: 'reading_preview_screenshot', status: 'unavailable'}));
    });
  }
  const frameResponses = new Map();
  const consoleCategories = new Set();
  const onFrameResponse = response => {
    const url = new URL(response.url());
    if (!isReadingPreviewOrigin(url, 'reading_preview_iframe')) return;
    const type = response.request().resourceType();
    const category = url.pathname === '/api/shell-config' ? 'shell_config'
      : url.pathname === '/login' ? 'login'
      : type === 'document' ? 'document' : type === 'script' ? 'script' : null;
    if (category) frameResponses.set(category, response.status());
  };
  const onConsole = message => {
    if (message.type() === 'error' || message.type() === 'warning') {
      const value = message.text();
      if (/ERR_BLOCKED|ERR_FAILED|ERR_ABORTED/.test(value)) consoleCategories.add('load_failure');
      else if (/frame-ancestors|refused to frame|x-frame-options/i.test(value)) consoleCategories.add('frame_policy');
      else if (/issuer|openid|oidc/i.test(value)) consoleCategories.add('identity');
      else consoleCategories.add('other');
    }
  };
  page.on('response', onFrameResponse);
  page.on('console', onConsole);
  stage('reading_preview_click');
  await withinReadingDeadline(() => start.click({timeout: 8000}), 8500);
  stage('reading_preview_iframe');
  const preview = page.locator('iframe[title="Draft app preview"]');
  await preview.waitFor({state: 'visible', timeout: 60000});
  assert.equal(page.context().pages().length, pages);
  stage('reading_preview_login_screen');
  const login = page.frameLocator('iframe[title="Draft app preview"]').getByRole('heading', {name: 'Sign in', exact: true});
  const frameSrc = readingPreviewFrameClass(await preview.getAttribute('src'));
  let loginVisible = false;
  try {
    await login.waitFor({state: 'visible', timeout: 15000});
    loginVisible = true;
  } finally {
    const child = page.frames().find(frame => frame.parentFrame() === page.mainFrame());
    console.log(JSON.stringify({
      phase: 'reading_preview_frame', frameSrc, frameUrl: readingPreviewFrameClass(child?.url()),
      loginVisible, statuses: Object.fromEntries(frameResponses), consoleCategories: [...consoleCategories],
    }));
    page.off('response', onFrameResponse);
    page.off('console', onConsole);
    if (!loginVisible && captureFrameFailure) await withinReadingDeadline(() => captureFrameFailure(preview), 3500).catch(() => {});
  }
  return preview;
}

export async function exerciseReadingFixture({ page, fixture, productRoot, output }) {
  const preflight = await fixture.preflight();
  assertFixturePreflight(preflight);
  const release = fixture.release;
  assert.equal(typeof release, 'function', 'Owned teardown callback required');
  const studioEvents = observeWorkflowUi(page);
  try {
    // This launch callback uses the existing synthetic native Studio login.
    await fixture.signInStudioOwner(page);
    const chatId = await startReadingList(page, productRoot, preflight);
    const baseline = await fixture.finishFactoryBuild(page, {
      chatId, approve: gate => approveReviewedCard(page, gate), studioEvents,
    });
    assert.equal(baseline.chatId, chatId);
    await openReadingDraftPreview(page, baseline, (studioPage, artifactId) =>
      fixture.assertPreviewVersion(studioPage, artifactId));

    const checkApp = async (artifact, heading) => {
      // Bind the saved-private-preview login pattern and exact generated
      // route/action names here. Never generate selectors or fake persisted IDs.
      const actors = await fixture.openPreviewActors(page, artifact);
      assert.deepEqual(actors.map(actor => actor.role), ['owner', 'reader', 'reader']);
      assert.equal(new Set(actors.map(actor => actor.page.context())).size, 3);
      for (const actor of actors) await fixture.assertSignedIn(actor, artifact);
      const books = [];
      for (const [index, actor] of actors.entries()) {
        const title = 'Fixture book ' + (index + 1);
        const id = await fixture.saveBook(actor, { title, heading });
        assert(typeof id === 'string' && id.length > 0);
        books.push({ title, id });
        await actor.page.reload();
        await fixture.assertOwnBook(actor, { title, id });
      }
      for (const [index, actor] of actors.entries()) {
        for (const [other, book] of books.entries()) {
          if (other !== index) await fixture.assertBookDenied(actor, book.id);
        }
      }

      const reader = actors[1];
      const secondId = await fixture.saveBook(reader, { title: 'Fixture second selected book', heading });
      assert(secondId && secondId !== books[1].id);
      const selected = [books[1].id, secondId];
      const events = observeWorkflowUi(reader.page);
      const plan = await fixture.startReadingPlan(reader, { selected, events });
      assert.deepEqual(plan.selectedBookIds, selected);
      for (const [kind, surface] of [['inline', plan.inline], ['artifact', plan.artifact]]) {
        await captureSurface({ ...surface, name: artifact.artifactId + '-' + kind, events, display: kind, output });
      }
      assert.ok(plan.id);
      await reopenSavedPlan(reader.page, () => fixture.openSavedPlan(reader, plan.id),
        plan.id, () => fixture.visiblePlanId(reader));
      await fixture.assertPlanDenied(actors[2], plan.id);
    };
    await checkApp(baseline, 'Add book');

    const request = page.getByRole('textbox', { name: 'App change request', exact: true });
    await request.fill(revision);
    await page.getByRole('button', { name: 'Apply change', exact: true }).click();
    const draft = await fixture.finishScopedEdit(page, {
      baseline, approve: gate => approveReviewedCard(page, gate),
    });
    assert.equal(draft.appId, baseline.appId);
    assert.equal(draft.parentArtifactId, baseline.artifactId);
    assert.equal(draft.appValidationStatus, 'passed');
    assert.equal(draft.changeClass, 'patch');
    assert(draft.artifactId && draft.artifactId !== baseline.artifactId);
    await fixture.assertPreviewVersion(page, baseline.artifactId);
    await page.getByRole('button', { name: 'Update preview', exact: true }).click();
    await fixture.assertPreviewVersion(page, draft.artifactId);
    await checkApp(draft, 'Save a book');
    return { baseline: baseline.artifactId, revised: draft.artifactId,
      dataEvidence: 'reseeded-and-reloaded-within-each-preview', paidCalls: 0 };
  } finally {
    const receipt = await release();
    assert.deepEqual(receipt, { ownedResourcesAbsent: true, externalProviderPosts: 0 });
  }
}
