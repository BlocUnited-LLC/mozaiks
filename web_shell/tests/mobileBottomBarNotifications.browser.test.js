import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const nodeModules = path.join(shell, 'node_modules');
const ui = path.resolve(shell, '../chat-ui/src');
const discover = { id: 'discover', label: 'Discover', path: '/discover', icon: 'store' };
const alerts = { id: 'notifications', label: 'Alerts', path: '/notifications' };
let script;
let browser;

before(async () => {
  const stubs = {
    NavigationProvider: `import {createContext,useContext} from 'react';export const NavigationContext=createContext(null);export const useNavigation=()=>useContext(NavigationContext);`,
    ChatUIContext: `import {createContext,useContext} from 'react';export const ChatContext=createContext(null);export const useChatUI=()=>useContext(ChatContext);`,
    useNavigationActions: 'export const useNavigationActions=()=>()=>{};',
    platform: `export default {getAccessToken:()=> 'fixture-token'};`,
    api: `export const authFetch=(url,options)=>{window.notificationSignals.push(options.signal||null);return fetch(url,options);};`,
  };
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React,{useState} from 'react';import {createRoot} from 'react-dom/client';import {BrowserRouter} from 'react-router-dom';
      import MobileBottomBar from ${JSON.stringify(path.join(ui, 'components/layout/MobileBottomBar.jsx'))};
      import {NavigationContext} from ${JSON.stringify(path.join(ui, 'providers/NavigationProvider'))};
      import {ChatContext} from ${JSON.stringify(path.join(ui, 'context/ChatUIContext'))};
      import {emitAppEvent} from ${JSON.stringify(path.join(ui, 'ui/hooks/useAppEventBus.js'))};
      window.notificationSignals=[];window.refreshNotificationCount=()=>emitAppEvent('notification.count_changed');
      function Fixture(){
        const [navigation,setNavigation]=useState(window.fixtureNavigation);
        const [open,setOpen]=useState(false);const [unread,setUnread]=useState(2);
        window.setBar=update=>setNavigation(current=>({...current,mobile:{...current.mobile,bottomBar:{...current.mobile.bottomBar,...update}}}));
        return <ChatContext.Provider value={{user:{id:'owner',roles:['member']},isInWidgetMode:true,isWidgetVisible:true,
          isChatOverlayOpen:open,setIsChatOverlayOpen:setOpen,unreadChatCount:unread,setUnreadChatCount:setUnread}}>
          <NavigationContext.Provider value={navigation}><MobileBottomBar/></NavigationContext.Provider>
        </ChatContext.Provider>;
      }
      createRoot(document.querySelector('main')).render(<BrowserRouter><Fixture/></BrowserRouter>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx', '.css': 'empty' },
    alias: Object.fromEntries(['react', 'react-dom', 'react-router-dom', 'react-icons'].map(name => [name, path.join(nodeModules, name)])),
    nodePaths: [nodeModules],
    define: { 'process.env.NODE_ENV': '"production"', 'process.env': '{}', 'import.meta.env': '{}' },
    plugins: [{ name: 'notification-host-boundaries', setup(builder) {
      builder.onResolve({ filter: /(?:NavigationProvider|ChatUIContext|useNavigationActions)(?:\.[jt]sx?)?$/ }, args => ({ path: path.basename(args.path).replace(/\.[jt]sx?$/, ''), namespace: 'fixture' }));
      builder.onResolve({ filter: /platform\/index\.js$/ }, () => ({ path: 'platform', namespace: 'fixture' }));
      builder.onResolve({ filter: /adapters\/api\.js$/ }, () => ({ path: 'api', namespace: 'fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, args => ({ contents: stubs[args.path], loader: 'jsx', resolveDir: shell }));
    } }],
  });
  script = bundle.outputFiles[0].text;
  browser = await chromium.launch();
});
after(async () => browser?.close());

async function fixture(t, { items = [discover, alerts], visible = true, notifications = true,
  width = 390, counts = [12, 3, 0, 5], held = [], malformed = [] } = {}) {
  const requests = [], releases = new Map();
  const server = http.createServer(async (request, response) => {
    if (request.url === '/api/notifications/count') {
      const index = requests.length;
      requests.push({ method: request.method, path: request.url });
      if (held.includes(index)) await new Promise(resolve => releases.set(index, resolve));
      response.setHeader('Content-Type', 'application/json');
      response.end(malformed.includes(index) ? '{' : JSON.stringify({ unread_count: counts[index] ?? 0 }));
      return;
    }
    const isScript = request.url === '/fixture.js';
    response.setHeader('Content-Type', isScript ? 'text/javascript' : 'text/html');
    response.end(isScript ? script : '<main></main><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { for (const release of releases.values()) release(); server.closeAllConnections(); return new Promise(resolve => server.close(resolve)); });
  const page = await browser.newPage({ viewport: { width, height: 800 } });
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
  await page.clock.pauseAt(new Date('2026-01-01T00:00:01Z'));
  await page.addInitScript(navigation => { window.fixtureNavigation = navigation; }, {
    mobile: { bottomBar: { visible, items } }, headerPages: [], header: { actions: [] },
    profile: { show: false }, notifications: { show: notifications, path: '/notifications' },
    auth: { runtime: { enabled: true } },
  });
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  return { page, requests, releases };
}

for (const width of [390, 1280]) {
  test(`a configured bar without a notification badge spends no notification reads (${width}px)`, async t => {
    const { page, requests } = await fixture(t, { items: [discover], width });
    await expect(page.getByRole('button', { name: 'Discover', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Open assistant', exact: true })).toBeVisible();
    await page.waitForLoadState('networkidle');
    t.diagnostic('server-received notification GETs: ' + JSON.stringify(requests));
    assert.deepEqual(requests, []);
    await page.clock.fastForward(30000);
    await page.evaluate(() => window.refreshNotificationCount());
    await page.waitForLoadState('networkidle');
    assert.deepEqual(requests, []);
    assert.equal(await page.evaluate(() => window.notificationSignals.length), 0);
  });
}

for (const [name, options] of [
  ['hidden bar', { visible: false }],
  ['role-filtered notification item', { items: [discover, { ...alerts, requiresRole: 'operator' }] }],
  ['disabled notifications', { notifications: false }],
]) {
  test(`${name} starts no notification read, poll or event refresh`, async t => {
    const { page, requests } = await fixture(t, options);
    await page.waitForLoadState('networkidle');
    assert.deepEqual(requests, []);
    await page.clock.fastForward(30000);
    await page.evaluate(() => window.refreshNotificationCount());
    await page.waitForLoadState('networkidle');
    assert.deepEqual(requests, []);
    if (name === 'hidden bar') await expect(page.getByRole('navigation')).toHaveCount(0);
    if (name === 'role-filtered notification item') await expect(page.getByRole('button', { name: 'Alerts', exact: true })).toHaveCount(0);
  });
}

test('a visible badge keeps its initial, 15-second and event refreshes plus its icons and assistant', async t => {
  const { page, requests } = await fixture(t);
  const alertsButton = page.getByRole('button', { name: 'Alerts', exact: true });
  const badge = alertsButton.locator('.shell-mobile-bottom-badge');
  await expect(badge).toHaveText('9+');
  assert.equal(await alertsButton.locator('svg').count(), 1);
  assert.equal(await page.getByRole('button', { name: 'Discover', exact: true }).locator('svg').count(), 1);
  assert.equal(requests.length, 1);
  await page.clock.fastForward(14999);
  assert.equal(requests.length, 1);
  await page.clock.fastForward(1);
  await expect(badge).toHaveText('3');
  assert.equal(requests.length, 2);
  await page.evaluate(() => window.refreshNotificationCount());
  await expect(badge).toHaveCount(0);
  assert.equal(requests.length, 3);
  await page.evaluate(() => window.refreshNotificationCount());
  await expect(badge).toHaveText('5');
  assert.equal(requests.length, 4);
  await page.getByRole('button', { name: 'Open assistant', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Close assistant', exact: true })).toHaveAttribute('aria-expanded', 'true');
  assert.equal(requests.length, 4);
});

for (const pending of ['initial', 'event']) {
  test(`removing the badge cancels a pending ${pending} read and rejects its late value`, async t => {
    const heldIndex = pending === 'initial' ? 0 : 1;
    const { page, requests, releases } = await fixture(t, {
      counts: pending === 'initial' ? [99, 3] : [5, 99, 3], held: [heldIndex],
    });
    if (pending === 'event') {
      await expect(page.getByRole('button', { name: 'Alerts', exact: true }).locator('.shell-mobile-bottom-badge')).toHaveText('5');
      await page.evaluate(() => window.refreshNotificationCount());
    }
    await expect.poll(() => requests.length).toBe(heldIndex + 1);
    await page.evaluate(items => window.setBar({ items }), [discover]);
    await expect(page.getByRole('button', { name: 'Alerts', exact: true })).toHaveCount(0);
    await expect.poll(() => page.evaluate(index => window.notificationSignals[index]?.aborted, heldIndex)).toBe(true);
    await page.clock.fastForward(30000);
    await page.evaluate(() => window.refreshNotificationCount());
    assert.equal(requests.length, heldIndex + 1);
    await page.evaluate(items => window.setBar({ items }), [discover, alerts]);
    const badge = page.getByRole('button', { name: 'Alerts', exact: true }).locator('.shell-mobile-bottom-badge');
    await expect(badge).toHaveText('3');
    releases.get(heldIndex)();
    await page.waitForLoadState('networkidle');
    await expect(badge).toHaveText('3');
    assert.equal(requests.length, heldIndex + 2);
  });
}

test('event parse failures retain the badge while polling failures keep their existing reset behavior', async t => {
  const { page, requests } = await fixture(t, { counts: [5], malformed: [1, 2] });
  const badge = page.getByRole('button', { name: 'Alerts', exact: true }).locator('.shell-mobile-bottom-badge');
  await expect(badge).toHaveText('5');
  await page.evaluate(() => window.refreshNotificationCount());
  await page.waitForLoadState('networkidle');
  await expect(badge).toHaveText('5');
  assert.equal(requests.length, 2);
  await page.clock.fastForward(15000);
  await expect(badge).toHaveCount(0);
  assert.equal(requests.length, 3);
});
