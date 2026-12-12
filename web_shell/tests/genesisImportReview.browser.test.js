import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import http from 'node:http'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { chromium, expect } from '@playwright/test'
import { build } from 'esbuild'

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const root = path.dirname(shell)
const archive = Buffer.from('neutral imported source archive')
const archiveSha256 = createHash('sha256').update(archive).digest('hex')
const manifestSha256 = 'b'.repeat(64)
const artifactId = 'av_imported'
const targetAppId = 'existing-app'
const buildRegistryId = 'factory-1'
const claim = {
  status: 'reserved', build_record_id: artifactId, bundle_name: 'existing-app-source',
  bundle_sha256: archiveSha256, manifest_sha256: manifestSha256,
  revision_id: 'a'.repeat(40), tree_id: 'c'.repeat(40), source_id: 'owner/repo',
}
const disclosure = {
  version: 'authored_app_root_disclosure_v1',
  validation_contract: 'authored_app_root_acceptance_v2',
  validation_scope: 'app_root_only',
  excluded_observer_checks: ['event_rejection'],
  statement: 'The selected app root passed canonical static checks and trusted external runtime probes. Event rejection remains outside this acceptance.',
  bundle_sha256: archiveSha256,
  manifest_sha256: manifestSha256,
  sha256: 'd'.repeat(64),
}
const version = {
  id: artifactId, app_id: targetAppId, version_number: 1,
  lifecycle_status: 'draft', validation_status: 'pending', app_validation_status: 'pending',
  commit_metadata: { metadata: { bundle_mode: 'brownfield_genesis_import' } },
}

async function fixture(t) {
  const stubs = {
    '@mozaiks/chat-ui': 'export const UIToolRenderer = () => <p>Generic AppWorkbench</p>;',
    '@mozaiks/chat-ui/hooks/useWorkflowStart.js': 'export const useWorkflowStart = () => ({ startWorkflow() {}, starting: false, error: null });',
    '@mozaiks/chat-ui/workspace': 'export const WorkspaceLayout = ({children}) => <div>{children}</div>;',
    '@mozaiks/chat-ui/context/ChatUIContext': 'export const useChatUI = () => ({})',
    'StudioShared.jsx': `
      export const ActionButton = ({children, onClick, disabled}) => <button onClick={onClick} disabled={disabled}>{children}</button>;
      export const IconButton = ActionButton;
      export const LinkButton = ({to, children}) => <a href={to}>{children}</a>;
      export const SurfaceCard = ({children}) => <section>{children}</section>;
      export const StudioSlideOver = ({open, children}) => open ? <aside>{children}</aside> : null;
      export const Panel = ({title, children}) => <section><h2>{title}</h2>{children}</section>;
      export const StatusPill = ({children}) => <span>{children}</span>;
      export const StudioErrorState = ({title, message}) => <div role="alert">{title}: {message}</div>;
      export const StudioInlineEmptyState = ({title}) => <p>{title}</p>;
      export const StudioLoadingState = ({label}) => <p>{label}</p>;
    `,
    'CarryForwardReportSummary.jsx': 'export default function Report() { return null; }',
    'AppStudioChrome.jsx': `
      export default function Hero({title}) { return <h1>{title}</h1>; }
      export const formatDateTimeLabel = () => 'Today';
    `,
    'appStudioDataHelpers.js': `
      export const getAppStudioSnapshot = (appId, data) => ({ buildHistory: data.buildHistory.artifact_versions });
    `,
    'useAppStudioData.js': `
      export const useAppStudioData = () => ({ data: window.fixtureData, loading: false, error: null, dataMode: 'live', refresh() {} });
    `,
  }
  const compiled = await build({
    stdin: {
      resolveDir: shell, loader: 'jsx', contents: `
        import React from 'react';
        import { createRoot } from 'react-dom/client';
        import { BrowserRouter, Route, Routes } from 'react-router-dom';
        import AppBuildReviewPage from ${JSON.stringify(path.join(root, 'factory_app/app/admin/pages/AppBuildReviewPage.jsx'))};
        import AppProjectPanel from ${JSON.stringify(path.join(root, 'factory_app/app/admin/pages/AppProjectPanel.jsx'))};
        window.mozaiksAuth = { getAccessToken: () => 'fixture-owner-token' };
        createRoot(document.getElementById('root')).render(
          <BrowserRouter><Routes>
            <Route path="/apps/:appId/activity" element={<AppBuildReviewPage />} />
            <Route path="/apps/:appId/building" element={<AppProjectPanel
              appId="hosted-app" app={window.fixtureData.registeredApp} buildRegistryId={${JSON.stringify(buildRegistryId)}} dataMode="live"
            />} />
            <Route path="/chat" element={<h1>Saved conversation</h1>} />
          </Routes></BrowserRouter>
        );
      `,
    },
    bundle: true, write: false, format: 'esm', jsx: 'automatic',
    nodePaths: [path.join(shell, 'node_modules')],
    alias: {
      react: path.join(shell, 'node_modules/react'),
      'react-dom': path.join(shell, 'node_modules/react-dom'),
      'react-router-dom': path.join(shell, 'node_modules/react-router-dom'),
    },
    plugins: [{ name: 'isolated-studio', setup(builder) {
      builder.onResolve({ filter: /@mozaiks\/chat-ui|(?:StudioShared|CarryForwardReportSummary|AppStudioChrome|appStudioDataHelpers|useAppStudioData)\.(?:jsx|js)$/ }, args => ({ path: args.path, namespace: 'fixture' }))
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, args => ({
        loader: 'jsx', resolveDir: shell,
        contents: stubs[args.path] || stubs[path.basename(args.path)],
      }))
    } }],
  })
  const html = '<!doctype html><div id="root"></div><script type="module" src="/fixture.js"></script>'
  const server = http.createServer((request, response) => {
    response.setHeader('Content-Type', request.url === '/fixture.js' ? 'text/javascript' : 'text/html')
    response.end(request.url === '/fixture.js' ? compiled.outputFiles[0].text : html)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve) }))
  const browser = await chromium.launch({ headless: true })
  t.after(() => browser.close())
  const baseUrl = `http://127.0.0.1:${server.address().port}`

  return async (subtest, {
    imported = true, selectedAppId = targetAppId, reviewAppId = targetAppId,
    reviewFailure = false, mismatchedClaim = false, badArchive = false, acceptanceFailure = false,
    recovery = null,
  } = {}) => {
    const page = await browser.newPage({ acceptDownloads: true })
    subtest.after(() => page.close())
    const selected = imported ? { ...version, app_id: selectedAppId } : {
      ...version, id: 'av_generated', commit_metadata: { metadata: {} },
    }
    const calls = { review: 0, download: 0, acceptance: [], bundle: 0, recovery: [], unexpected: [], errors: [] }
    const reviewState = recovery?.lifecycle === 'review'
    const currentChat = reviewState ? 'saved-generation' : 'current-design'
    await page.addInitScript(data => { window.fixtureData = data }, {
      summary: { app: {} }, buildRegistryId,
      buildHistory: { artifact_versions: [selected] },
      registeredApp: { app_id: targetAppId, chat_app_id: 'factory-host', build_registry_id: buildRegistryId, status: recovery?.lifecycle || 'building',
        current_build_run: { phase: 'genesis', build_id: 'genesis', active_chat_id: currentChat,
          artifact_version_id: reviewState ? 'saved-artifact' : null,
          active_workflow_id: recovery?.workflow || (reviewState ? 'AppGenerator' : 'DesignDocs') } },
    })
    page.on('pageerror', error => calls.errors.push(error.message))
    subtest.after(() => {
      assert.deepEqual(calls.errors, [])
      assert.deepEqual(calls.unexpected, [])
    })
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin === baseUrl && (request.isNavigationRequest() || url.pathname === '/fixture.js')) return route.continue()
      if (url.origin !== baseUrl) { calls.unexpected.push(request.url()); return route.abort() }
      if (recovery && url.pathname === '/api/studio/build/history') return route.fulfill({ json: { artifact_versions: [] } })
      if (recovery && url.pathname === `/api/apps/factory-host/chats/${currentChat}/recover-saved-app`) {
        calls.recovery.push({ method: request.method(), auth: request.headers().authorization, body: request.postData() })
        if (request.method() === 'GET') return route.fulfill({ json: { available: recovery.available, published: recovery.published } })
        if (request.method() === 'POST') return route.fulfill({ status: recovery.status || 200, json: recovery.receipt })
      }
      if (url.pathname.endsWith('/review')) {
        calls.review += 1
        assert.equal(url.searchParams.get('build_registry_id'), buildRegistryId)
        if (reviewFailure && calls.review === 1) return route.fulfill({ status: 503, json: { detail: 'Review temporarily unavailable' } })
        return route.fulfill({ json: {
          app_id: reviewAppId, artifact_version: { ...version, app_id: reviewAppId },
          genesis_import: mismatchedClaim ? { ...claim, build_record_id: 'av_another' } : claim,
          genesis_acceptance_disclosure: disclosure,
        } })
      }
      if (url.pathname.endsWith('/download')) {
        calls.download += 1
        assert.equal(request.headers().authorization, 'Bearer fixture-owner-token')
        return route.fulfill({ body: badArchive && calls.download === 1 ? Buffer.from('altered archive') : archive, contentType: 'application/zip' })
      }
      if (url.pathname.endsWith('/accept-genesis')) {
        calls.acceptance.push({ body: request.postDataJSON(), headers: request.headers() })
        if (acceptanceFailure && calls.acceptance.length === 1) {
          return route.fulfill({ status: 409, json: { detail: 'Source reservation changed' } })
        }
        return route.fulfill({ json: {
          accepted: true, app_id: targetAppId,
          genesis_import: { ...claim, status: 'accepted', acceptance: { accepted_by: 'owner' } },
          artifact_version: { ...version, lifecycle_status: 'current', validation_status: 'passed', app_validation_status: 'passed' },
        } })
      }
      if (url.pathname.endsWith('/bundle')) {
        calls.bundle += 1
        return route.fulfill({ json: {
          app_id: targetAppId, artifact_version_id: 'av_generated', build_family: 'app_bundle',
          build_key: 'app_bundle', workbench_ui: { component: 'AppWorkbench', workflow_name: 'AppGenerator' },
          workbench: { artifact_version_id: 'av_generated', target_app_id: targetAppId, build_registry_id: buildRegistryId, build_family: 'app_bundle' },
        } })
      }
      calls.unexpected.push(request.url())
      return route.abort()
    })
    await page.goto(recovery ? `${baseUrl}/apps/hosted-app/building` : `${baseUrl}/apps/${targetAppId}/activity`)
    return { page, calls }
  }
}

test('Studio validates a saved first build through the current chat binding', async t => {
  const open = await fixture(t)
  const receipt = { target_app_id: targetAppId, build_registry_id: buildRegistryId, build_id: 'genesis', artifact_version_id: 'saved-artifact',
    source_chat_id: 'saved-generation' }
  await t.test('unavailable recovery is hidden', async subtest => {
    const { page, calls } = await open(subtest, { recovery: { available: false } })
    await expect.poll(() => calls.recovery.length).toBe(1)
    await expect(page.getByRole('button', { name: 'Validate saved build' })).toHaveCount(0)
  })
  await t.test('other workflow steps do not request recovery', async subtest => {
    const { page, calls } = await open(subtest, { recovery: { available: true, workflow: 'AgentGenerator' } })
    await expect(page.getByRole('heading', { name: 'Documents' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Validate saved build' })).toHaveCount(0)
    assert.deepEqual(calls.recovery, [])
  })
  await t.test('a normal app review uses the ordinary Project action', async subtest => {
    const { page, calls } = await open(subtest, { recovery: { lifecycle: 'review', available: false, published: false } })
    await expect.poll(() => calls.recovery.length).toBe(1)
    await expect(page.getByRole('link', { name: 'Review the app' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Open saved app in chat' })).toHaveCount(0)
  })
  await t.test('refresh after publication repairs the saved view on click and opens its original chat', async subtest => {
    const { page, calls } = await open(subtest, { recovery: { lifecycle: 'review', available: true, published: true, receipt } })
    const button = page.getByRole('button', { name: 'Open saved app in chat' })
    await expect(button).toBeVisible()
    await page.reload()
    await button.click()
    await expect(page.getByRole('heading', { name: 'Saved conversation' })).toBeVisible()
    assert.deepEqual(Object.fromEntries(new URL(page.url()).searchParams), {
      mode: 'workflow', workflow: 'AppGenerator', chat_id: 'saved-generation', app_id: 'factory-host',
    })
    assert.deepEqual(calls.recovery, ['GET', 'GET', 'POST'].map(method => ({ method, auth: 'Bearer fixture-owner-token', body: null })))
  })
  await t.test('a mismatched published version or generation chat never navigates', async subtest => {
    for (const patch of [{ artifact_version_id: 'other' }, { source_chat_id: 'other-generation' }]) {
      const { page } = await open(subtest, { recovery: { lifecycle: 'review', available: true, published: true, receipt: { ...receipt, ...patch } } })
      await page.getByRole('button', { name: 'Open saved app in chat' }).click()
      await expect(page.getByRole('alert')).toBeVisible()
      await expect(page).toHaveURL(/\/building$/)
    }
  })
  await t.test('ownership denial and mismatched receipts stay on the selected app', async subtest => {
    for (const recovery of [
      { available: true, status: 403, receipt: { detail: 'Build unavailable.' } },
      { available: true, receipt: { ...receipt, build_id: 'other-build' } },
      { available: true, receipt: { ...receipt, source_chat_id: 'current-design' } },
    ]) {
      const { page } = await open(subtest, { recovery })
      await page.getByRole('button', { name: 'Validate saved build' }).click()
      await expect(page.getByRole('alert')).toBeVisible()
      await expect(page).toHaveURL(/\/building$/)
    }
  })
  await t.test('mobile Project opens the bound review after exact acknowledgement', async subtest => {
    const { page, calls } = await open(subtest, { imported: false, recovery: { available: true, receipt } })
    await page.setViewportSize({ width: 390, height: 844 })
    const validate = page.getByRole('button', { name: 'Validate saved build' })
    await expect(validate).toBeInViewport()
    await validate.click()
    const review = page.getByRole('link', { name: 'Open saved app in chat' })
    await expect(review).toBeInViewport()
    await review.click()
    await expect(page.getByRole('heading', { name: 'Saved conversation' })).toBeVisible()
    const destination = new URL(page.url())
    assert.equal(destination.pathname, '/chat')
    assert.deepEqual(Object.fromEntries(destination.searchParams), {
      mode: 'workflow', workflow: 'AppGenerator', chat_id: receipt.source_chat_id, app_id: 'factory-host',
    })
    assert.deepEqual(calls.recovery, ['GET', 'POST'].map(method => ({ method, auth: 'Bearer fixture-owner-token', body: null })))
  })
})

test('imported Genesis requires verified archive inspection and exact digest acknowledgement', async t => {
  const open = await fixture(t)
  await t.test('acceptance is scoped to the selected claim and never opens generic review', async subtest => {
    const { page, calls } = await open(subtest)
    await expect(page.getByRole('heading', { name: 'Review imported Genesis source' })).toBeVisible()
    await expect(page.getByText(archiveSha256)).toBeVisible()
    await expect(page.getByText(manifestSha256)).toBeVisible()
    await expect(page.getByText('What this acceptance proves')).toBeVisible()
    await expect(page.getByText('Unverified observer check: event rejection', { exact: false })).toBeVisible()
    await expect(page.getByText('Generic AppWorkbench')).toHaveCount(0)
    const accept = page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })
    const acknowledgement = page.getByRole('checkbox')
    await expect(accept).toBeDisabled()
    await expect(acknowledgement).toBeDisabled()
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download verified source archive' }).click()
    assert.equal((await download).suggestedFilename(), 'existing-app-source.zip')
    await expect(acknowledgement).toBeEnabled()
    await expect(accept).toBeDisabled()
    await acknowledgement.check()
    await accept.click()
    await expect(page.getByText('Accepted baseline')).toBeVisible()
    await expect(page.getByText('It has not been deployed.', { exact: false })).toBeVisible()
    assert.equal(calls.bundle, 0)
    assert.equal(calls.acceptance.length, 1)
    assert.equal(calls.acceptance[0].headers.authorization, 'Bearer fixture-owner-token')
    assert.deepEqual(calls.acceptance[0].body, {
      confirm_exact_source_review: true,
      reviewed_bundle_sha256: archiveSha256,
      reviewed_manifest_sha256: manifestSha256,
      disclosure_version: disclosure.version,
      disclosure_sha256: disclosure.sha256,
    })
  })
  await t.test('changed download bytes fail closed and can be retried', async subtest => {
    const { page, calls } = await open(subtest, { badArchive: true })
    await expect(page.getByRole('heading', { name: 'Review imported Genesis source' })).toBeVisible()
    await page.getByRole('button', { name: 'Download verified source archive' }).click()
    await expect(page.getByRole('alert')).toContainText('SHA-256 differs')
    await expect(page.getByRole('checkbox')).toBeDisabled()
    await expect(page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })).toBeDisabled()
    assert.equal(calls.acceptance.length, 0)
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download verified source archive' }).click()
    await download
    await expect(page.getByRole('checkbox')).toBeEnabled()
  })
  await t.test('failed review load offers a retry without exposing acceptance', async subtest => {
    const { page, calls } = await open(subtest, { reviewFailure: true })
    await expect(page.getByRole('alert')).toContainText('Review temporarily unavailable')
    await expect(page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })).toHaveCount(0)
    await page.getByRole('button', { name: 'Retry loading review' }).click()
    await expect(page.getByRole('heading', { name: 'Review imported Genesis source' })).toBeVisible()
    assert.equal(calls.review, 2)
  })
  await t.test('a claim for another artifact fails closed before download or acceptance', async subtest => {
    const { page, calls } = await open(subtest, { mismatchedClaim: true })
    await expect(page.getByRole('alert')).toContainText('does not match the selected imported source')
    await expect(page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })).toHaveCount(0)
    assert.equal(calls.download, 0)
    assert.equal(calls.acceptance.length, 0)
  })
  await t.test('a selected source for another route app never loads or accepts', async subtest => {
    const { page, calls } = await open(subtest, { selectedAppId: 'another-app' })
    await expect(page.getByRole('alert')).toContainText('selected Genesis source belongs to another app')
    await expect(page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })).toHaveCount(0)
    assert.equal(calls.review, 0)
    assert.equal(calls.acceptance.length, 0)
  })
  await t.test('a review target for another route app cannot enable source acceptance', async subtest => {
    const { page, calls } = await open(subtest, { reviewAppId: 'another-app' })
    await expect(page.getByRole('alert')).toContainText('does not match the selected imported source')
    await expect(page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })).toHaveCount(0)
    assert.equal(calls.review, 1)
    assert.equal(calls.acceptance.length, 0)
  })
  await t.test('409 reloads source review and requires a new download and acknowledgement', async subtest => {
    const { page, calls } = await open(subtest, { acceptanceFailure: true })
    await expect(page.getByRole('heading', { name: 'Review imported Genesis source' })).toBeVisible()
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download verified source archive' }).click()
    await download
    await page.getByRole('checkbox').check()
    await page.getByRole('button', { name: 'Accept exact source as Genesis baseline' }).click()
    await expect.poll(() => calls.review).toBe(2)
    await expect(page.getByRole('alert')).toContainText('Source reservation changed')
    await expect(page.getByRole('checkbox')).toBeDisabled()
    await expect(page.getByRole('button', { name: 'Accept exact source as Genesis baseline' })).toBeDisabled()
    assert.equal(calls.acceptance.length, 1)
    const secondDownload = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download verified source archive' }).click()
    await secondDownload
    await page.getByRole('checkbox').check()
    await page.getByRole('button', { name: 'Accept exact source as Genesis baseline' }).click()
    await expect(page.getByText('Accepted baseline')).toBeVisible()
    assert.equal(calls.download, 2)
    assert.equal(calls.acceptance.length, 2)
    assert.deepEqual(calls.acceptance[0].body, calls.acceptance[1].body)
  })
  await t.test('ordinary generated versions retain their saved workbench', async subtest => {
    const { page, calls } = await open(subtest, { imported: false })
    await expect(page.getByText('Generic AppWorkbench')).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Review imported Genesis source' })).toHaveCount(0)
    assert.equal(calls.bundle, 1)
    assert.equal(calls.review, 0)
  })
})
