import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const nodeModules = path.join(shell, 'node_modules');
let script;
let browser;

before(async () => {
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React,{useEffect,useState} from 'react';import {createRoot} from 'react-dom/client';
      import ConfigValidationOverlay from ${JSON.stringify(path.resolve(shell, '../chat-ui/src/config/ConfigValidationOverlay.jsx'))};
      window.validationEffects={setups:0,cleanups:0};
      function StrictModeProbe(){useEffect(()=>{window.validationEffects.setups+=1;return()=>{window.validationEffects.cleanups+=1;};},[]);return null;}
      function Fixture(){const [visible,setVisible]=useState(true);window.setOverlayVisible=setVisible;
        useEffect(()=>{window.overlayVisible=visible;},[visible]);
        return <><StrictModeProbe/>{visible&&<ConfigValidationOverlay/>}</>;}
      createRoot(document.querySelector('main')).render(<React.StrictMode><Fixture/></React.StrictMode>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic',
    alias: Object.fromEntries(['react', 'react-dom'].map(name => [name, path.join(nodeModules, name)])),
    nodePaths: [nodeModules],
    define: { 'process.env.NODE_ENV': '"development"', 'import.meta.env': '{}' },
  });
  script = bundle.outputFiles[0].text;
  browser = await chromium.launch();
});
after(async () => browser?.close());

async function fixture(t, { themeStatus = 200, holdTheme = false } = {}) {
  const requests = [];
  let releaseTheme;
  const gate = holdTheme ? new Promise(resolve => { releaseTheme = resolve; }) : Promise.resolve();
  const server = http.createServer(async (request, response) => {
    if (request.url === '/api/theme-config' || request.url === '/api/shell-config') {
      requests.push({ method: request.method, path: request.url });
      if (request.url === '/api/theme-config') await gate;
      response.statusCode = request.url === '/api/theme-config' ? themeStatus : 200;
      response.setHeader('Content-Type', 'application/json');
      response.end('{}');
      return;
    }
    const isScript = request.url === '/fixture.js';
    response.setHeader('Content-Type', isScript ? 'text/javascript' : 'text/html');
    response.end(isScript ? script : '<main></main><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { releaseTheme?.(); server.closeAllConnections(); return new Promise(resolve => server.close(resolve)); });
  const page = await browser.newPage();
  t.after(() => page.close());
  const errors = [], validationLogs = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.text().includes('[CONFIG]')) validationLogs.push(message.text()); });
  t.after(() => assert.deepEqual(errors, []));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  return { page, requests, validationLogs, releaseTheme };
}

test('discarded StrictMode setup spends no config reads while the live overlay still validates and dismisses', async t => {
  const { page, requests, validationLogs } = await fixture(t);
  await expect(page.getByText(/^Config check:/)).toBeVisible();
  await page.waitForLoadState('networkidle');
  assert.deepEqual(await page.evaluate(() => window.validationEffects), { setups: 2, cleanups: 1 });
  t.diagnostic('server-received config GETs: ' + JSON.stringify(requests));
  assert.deepEqual(requests, [
    { method: 'GET', path: '/api/theme-config' }, { method: 'GET', path: '/api/shell-config' },
  ]);
  assert.equal(validationLogs.length, 1);
  await page.getByRole('button', { name: 'Show details', exact: true }).click();
  await expect(page.getByText('Missing "identity.name". Your app will show as "App" in the browser tab.', { exact: true })).toBeVisible();
  await expect(page.getByText(/Missing "assets" block/)).toBeVisible();
  await page.getByRole('button', { name: 'Hide details', exact: true }).click();
  await expect(page.getByText(/Missing "assets" block/)).toHaveCount(0);
  await page.getByTitle('Dismiss', { exact: true }).click();
  await expect(page.getByText(/^Config check:/)).toHaveCount(0);
  await page.evaluate(() => window.setOverlayVisible(false));
  await expect.poll(() => page.evaluate(() => window.overlayVisible)).toBe(false);
  await page.evaluate(() => window.setOverlayVisible(true));
  await expect(page.getByText(/^Config check:/)).toBeVisible();
  await page.waitForLoadState('networkidle');
  assert.deepEqual(requests.map(request => request.path), [
    '/api/theme-config', '/api/shell-config', '/api/theme-config', '/api/shell-config',
  ], 'a real remount performs fresh validation without reusing an earlier result');
  assert.equal(validationLogs.length, 2);
});

test('a live validator failure still shows its existing config diagnostic', async t => {
  const { page, requests } = await fixture(t, { themeStatus: 503 });
  await expect(page.getByText(/^Config check:/)).toBeVisible();
  await page.getByRole('button', { name: 'Show details', exact: true }).click();
  await expect(page.getByText(/Could not load or parse theme_config.json: HTTP 503/)).toBeVisible();
  await page.waitForLoadState('networkidle');
  assert.deepEqual(requests.map(request => request.path), ['/api/theme-config', '/api/shell-config']);
});

test('unmounting a started validation keeps late results out of the overlay and console', async t => {
  const { page, requests, validationLogs, releaseTheme } = await fixture(t, { holdTheme: true });
  await expect.poll(() => requests.filter(request => request.path === '/api/theme-config').length).toBe(1);
  await page.evaluate(() => window.setOverlayVisible(false));
  await expect.poll(() => page.evaluate(() => window.overlayVisible)).toBe(false);
  releaseTheme();
  await page.waitForLoadState('networkidle');
  assert.deepEqual(requests.map(request => request.path), ['/api/theme-config', '/api/shell-config']);
  assert.deepEqual(validationLogs, []);
  await expect(page.getByText(/^Config check:/)).toHaveCount(0);
});
