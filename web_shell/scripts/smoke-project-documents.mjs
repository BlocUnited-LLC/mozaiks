// Real Studio HTTP/JWT/Mongo browser proof. Python seeds records and starts the host.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';

const fixture = JSON.parse(process.env.PROJECT_DOCUMENT_PROOF);
const token = process.env.PROJECT_DOCUMENT_OWNER_TOKEN;
const foreignToken = process.env.PROJECT_DOCUMENT_FOREIGN_TOKEN;
assert.ok(token && foreignToken, 'Python must supply ephemeral signed tokens');
const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);
const pages = path.join(root, 'factory_app/app/admin/pages');
const bundle = await build({
  stdin: { contents: `import React from 'react';import{createRoot}from'react-dom/client';import{BrowserRouter,Routes,Route,useParams,useLocation,useNavigate}from'react-router-dom';
    import Project from ${JSON.stringify(path.join(pages, 'AppProjectPanel.jsx'))};
    window.mozaiksAuth={getAccessToken:()=> ${JSON.stringify(token)}};
    function Selected(){const{appId}=useParams();const[app,setApp]=React.useState(null);React.useEffect(()=>{fetch('/api/studio/apps',{headers:{Authorization:'Bearer '+${JSON.stringify(token)}}}).then(r=>{if(!r.ok)throw Error('Apps read failed');return r.json()}).then(v=>setApp(v.apps.find(a=>a.app_id===appId)));},[appId]);return app?<main className="mx-auto max-w-6xl p-4"><h1 className="mb-4 text-xl">Project documents</h1><Project appId={appId} buildRegistryId={app.build_registry_id} dataMode="live" app={app}/></main>:<p>Loading app…</p>;}
    function Chat(){const location=useLocation();const navigate=useNavigate();const[error,setError]=React.useState(null);const chatId=new URLSearchParams(location.search).get('chat_id');return <main className="p-6"><h1>Saved workflow session</h1><p>Persisted launch proof; model execution is outside this probe.</p><button onClick={async()=>{try{const r=await fetch('/api/studio/build/dashboard-link?chat_id='+encodeURIComponent(chatId),{headers:{Authorization:'Bearer '+${JSON.stringify(token)}}});if(!r.ok)throw Error('Return denied');navigate((await r.json()).path);}catch(e){setError(e.message)}}}>Return to Docs</button>{error&&<p role="alert">{error}</p>}</main>}
    createRoot(document.getElementById('root')).render(<BrowserRouter><Routes><Route path="/apps/:appId/building" element={<Selected/>}/><Route path="/chat" element={<Chat/>}/></Routes></BrowserRouter>);`, resolveDir: shell, loader: 'jsx' },
  define: { 'process.env': '{}', 'process.env.NODE_ENV': '"test"', 'import.meta.env': '{}' },
  bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx', '.png': 'dataurl' },
  nodePaths: [path.join(shell, 'node_modules')], alias: {
    react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom'),
    'react-router-dom': path.join(shell, 'node_modules/react-router-dom'), 'react-icons': path.join(shell, 'node_modules/react-icons'),
    '@mozaiks/chat-ui/ui': path.join(root, 'chat-ui/src/ui/index.js'),
    '@mozaiks/chat-ui/hooks/useWorkflowStart.js': path.join(root, 'chat-ui/src/hooks/useWorkflowStart.js'),
  },
  plugins: [{ name: 'proof-context', setup(builder) {
    builder.onResolve({ filter: /ChatUIContext$/ }, args => ({ path: args.path, namespace: 'proof' }));
    builder.onLoad({ filter: /.*/, namespace: 'proof' }, () => ({ contents: `const context={user:{id:${JSON.stringify(fixture.owner_user_id)},app_id:${JSON.stringify(fixture.host_app_id)}},config:{appId:${JSON.stringify(fixture.host_app_id)}},auth:{getAccessToken:()=>${JSON.stringify(token)}}};export const useChatUI=()=>context;` }));
  } }],
});
const stylesheet = path.join(shell, 'styles.css');
const styles = await postcss([tailwindcss()]).process((await fs.readFile(stylesheet, 'utf8'))
  + '\n@source "' + pages.replaceAll('\\', '/') + '";\n@source "' + path.join(root, 'chat-ui/src/ui').replaceAll('\\', '/') + '";', { from: stylesheet });
const requests = [];
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname.startsWith('/api/')) {
    let body = '';for await (const part of req) body += part;
    const response = await fetch(fixture.backend + req.url, { method: req.method,
      headers: { ...(req.headers.authorization ? { Authorization: req.headers.authorization } : {}), ...(body ? { 'Content-Type': 'application/json' } : {}) },
      ...(body ? { body } : {}) });
    requests.push({ method: req.method, path: url.pathname, status: response.status });
    res.writeHead(response.status, { 'Content-Type': 'application/json' });res.end(await response.text());return;
  }
  res.setHeader('Content-Type', url.pathname === '/proof.js' ? 'text/javascript' : 'text/html');
  res.end(url.pathname === '/proof.js' ? bundle.outputFiles[0].text : '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><style>' + styles.css + '</style><div id="root"></div><script type="module" src="/proof.js"></script>');
});
await new Promise(resolve => server.listen(fixture.ui_port, '127.0.0.1', resolve));
const browser = await chromium.launch();
const evidence = [];
try {
  const documentURL = fixture.backend + `/api/studio/apps/${fixture.target_app_id}/documents/${fixture.selected_version_id}`;
  for (const [label, credential, status] of [['owner', token, 200], ['foreign', foreignToken, 404], ['anonymous', null, 401], ['invalid', 'invalid', 401]]) {
    const response = await fetch(documentURL, { headers: credential ? { Authorization: 'Bearer ' + credential } : {} });
    assert.equal(response.status, status, label + ' read scope');
    evidence.push({ check: label + ' scope', status: response.status });
  }
  let launchedChatId;
  for (const width of [1280, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, timezoneId: 'America/New_York' });page.setDefaultTimeout(20000);
    const failures = [];page.on('pageerror', error => failures.push(error.message));
    try {
      const base = `http://127.0.0.1:${fixture.ui_port}`;
      await page.goto(base + `/apps/${fixture.target_app_id}/building`);
      await page.getByText(/^All versions/).click();
      await page.getByRole('button', { name: /Design · Version 1/ }).click();
      await expect(page).toHaveURL(new RegExp('document=' + fixture.selected_version_id));
      await expect(page.getByText('The selected historical design', { exact: true })).toBeVisible();
      await page.getByText('Inputs and connected workflows', { exact: true }).click();
      await expect(page.getByRole('link', { name: /Idea & value · Version 1/ })).toHaveAttribute('href', `/apps/${fixture.target_app_id}/building?document=${fixture.selected_input_id}`);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
      await page.screenshot({ path: path.join(fixture.output_dir, `documents-${width}.png`), fullPage: true });
      if (width === 1280) {
        await page.getByRole('button', { name: 'Revise this version', exact: true }).click();
        await page.locator('textarea').fill('Keep the selected design; increase spacing in its document cards.');
        await page.getByRole('button', { name: 'Prepare revision', exact: true }).click();
        const routeMessage = fixture.change_class === 'design' ? 'Recommended route: DesignDocs.' : 'Scoped patch stays with DesignDocs.';
        await expect(page.getByText(routeMessage, { exact: true })).toBeVisible();
        await page.screenshot({ path: path.join(fixture.output_dir, `revision-confirmation-${width}.png`), fullPage: true });
        await page.setViewportSize({ width, height: 1500 });
        await page.screenshot({ path: path.join(fixture.output_dir, `revision-path-${width}.png`), fullPage: true });
        await page.setViewportSize({ width, height: 900 });
        await page.getByRole('button', { name: 'Continue in DesignDocs', exact: true }).click();
        await expect(page.getByRole('heading', { name: 'Saved workflow session' })).toBeVisible();
        launchedChatId = new URL(page.url()).searchParams.get('chat_id');
        assert.ok(launchedChatId);
        await page.getByRole('button', { name: 'Return to Docs', exact: true }).click();
        await expect(page).toHaveURL(new RegExp('document=' + fixture.selected_version_id));
        await expect(page.getByRole('button', { name: 'Resume workflow', exact: true })).toBeVisible();
      }
      await page.getByRole('button', { name: 'Resume workflow', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Saved workflow session' })).toBeVisible();
      assert.equal(new URL(page.url()).searchParams.get('chat_id'), launchedChatId);
      await page.getByRole('button', { name: 'Return to Docs', exact: true }).click();
      await expect(page).toHaveURL(new RegExp('document=' + fixture.selected_version_id));
      await expect(page.getByText('The selected historical design', { exact: true })).toBeVisible();
      await page.screenshot({ path: path.join(fixture.output_dir, `resume-${width}.png`), fullPage: true });
      assert.deepEqual(failures, []);
      evidence.push({ check: `${width}px exact version, launch/resume, owned return`, status: 'passed' });
    } finally { await page.close(); }
  }
  assert.ok(requests.some(row => row.method === 'POST' && row.path === '/api/workflows/trigger' && row.status === 200));
  assert.ok(requests.some(row => row.method === 'POST' && row.path.endsWith('/resume') && row.status === 200));
  await fs.writeFile(path.join(fixture.output_dir, 'browser-evidence.json'), JSON.stringify({ checks: evidence, requests }, null, 2));
  console.log(JSON.stringify({ status: 'passed', checks: evidence, screenshots: ['documents-1280.png', 'documents-390.png'] }));
} finally {
  await browser.close();
  await new Promise(resolve => { server.closeAllConnections();server.close(resolve); });
}
