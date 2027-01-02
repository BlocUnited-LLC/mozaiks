import { installRenewal, renew } from './studioRenewalFixture.js';
import assert from 'node:assert/strict';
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

test('requester and app support inbox retain usable reply fields on mobile and desktop', async t => {
  const bundle = await build({
    stdin: { contents: `
      import React from 'react';
      import { flushSync } from 'react-dom';
      import { renewableSession } from './tests/studioRenewalFixture.js';
      import {createRoot} from 'react-dom/client';
      import {BrowserRouter, Routes, Route} from 'react-router-dom';
      import UserSupportPanel from ${JSON.stringify(path.join(pages, 'UserSupportPanel.jsx'))};
      import AppSupportPage from ${JSON.stringify(path.join(pages, 'AppSupportPage.jsx'))};
      window.actions=[];
      window.requests=[{request_id:'ticket',subject:'Account issue',subject_app_id:'notes',
        subject_app_name:'Notes',status:'open',message_thread_id:'thread',
        messages:[{role:'user',content:'Please help'}]}];
      const login=window.testRenewal && await renewableSession((user,token)=>{
        window.owner=user;
        flushSync(()=>window.renderApp());
        window.fixtureToken=token;
      });
      window.mozaiksAuth=login?.adapter;
      window.owner=login?.initialUser || {id:'owner-1'};
      const appRoot=createRoot(document.getElementById('root'));
      window.renderApp=()=>appRoot.render(<BrowserRouter><Routes>
        <Route path="/me" element={<UserSupportPanel data={{requests:window.requests}}/>}/>
        <Route path="/apps/:appId/support" element={<AppSupportPage/>}/>
      </Routes></BrowserRouter>);
      window.renderApp();
    `, resolveDir: shell, loader: 'jsx' },
    bundle: true, write: false, format: 'esm', jsx: 'automatic',
    nodePaths: [path.join(shell, 'node_modules')],
    loader: { '.js': 'jsx', '.css': 'empty', '.png': 'dataurl' },
    alias: {
      react: path.join(shell, 'node_modules/react'),
      'react-dom': path.join(shell, 'node_modules/react-dom'),
      'react-router-dom': path.join(shell, 'node_modules/react-router-dom'),
      '@mozaiks/chat-ui/ui': path.join(root, 'chat-ui/src/ui/index.js'),
    },
    plugins: [{ name: 'support-boundaries', setup(builder) {
      builder.onResolve({ filter: /studioApi\.js$|ChatUIContext$|NavigationProvider$|StudioShared\.jsx$|AppStudioChrome\.jsx$|^@mozaiks\/chat-ui\/workspace$/ }, args => ({ path: args.path, namespace: 'fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, args => ({ contents:
        args.path.endsWith('ChatUIContext') ? 'export const useChatUI=()=>({user:window.owner,auth:window.mozaiksAuth});' :
        args.path.endsWith('NavigationProvider') ? "import {createContext} from 'react';export const NavigationContext=createContext(null);" :
        args.path.endsWith('studioApi.js') ? `
          export async function studioModuleAction(module,action,params){
            window.actions.push({module,action,params});
            return {success:true};
          }
          export async function studioFetch(url,options){
            const params=JSON.parse(options?.body||'{}');
            window.actions.push({url,params});
            if(url.endsWith('list_support_requests') && window.failList){
              const status=window.failList;
              window.failList=0;
              return {ok:false,status};
            }
            if(url.endsWith('list_support_requests') && window.holdList){
              window.holdList=false;
              const requests=structuredClone(window.requests);
              await new Promise(resolve=>{window.releaseList=resolve});
              return {ok:true,json:async()=>({success:true,requests})};
            }
            if(url.endsWith('add_support_message')){
              if(window.holdSend)await new Promise(resolve=>{window.releaseSend=resolve});
              if(window.failNext){window.failNext=false;return {ok:true,json:async()=>({success:false,error:'Try again'})};}
              window.requests.find(request=>request.request_id===params.request_id).messages.push({role:'operator',content:params.message});
            }
            return {ok:true,json:async()=>({success:true,requests:window.requests})};
          }` : args.path.endsWith('StudioShared.jsx') ? `
          export const Panel=({children})=>children;
          export const StatusPill=({children})=>children;
          export const StudioLoadingState=()=>null;
          export const StudioErrorState=({title})=><p role="alert">{title}</p>;
        ` : args.path.endsWith('AppStudioChrome.jsx') ? `
          export const WorkspaceStudioHero=({subtitle})=><p>{subtitle}</p>;
          export const formatCompactNumber=value=>String(value);
        ` : 'export const WorkspaceLayout=({children})=>children;', loader: 'jsx', resolveDir: shell }));
    } }],
  });
  const styles = await postcss([tailwindcss()]).process(
    (await fs.readFile(path.join(shell, 'styles.css'), 'utf8'))
      + `\n@source "${path.join(root, 'chat-ui/src/ui').replaceAll('\\', '/')}";`
      + `\n@source "${pages.replaceAll('\\', '/')}";`,
    { from: path.join(shell, 'styles.css') },
  );
  const html = `<html><head><meta name="viewport" content="width=device-width,initial-scale=1"><style>${styles.css}</style></head><body style="margin:0;padding:16px"><div id="root"></div><script type="module" src="/fixture.js"></script></body></html>`;
  const server = http.createServer((request, response) => {
    response.setHeader('Content-Type', request.url === '/fixture.js' ? 'text/javascript' : 'text/html');
    response.end(request.url === '/fixture.js' ? bundle.outputFiles[0].text : html);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  for (const width of [390, 820, 1280]) await t.test(width + 'px silent renewal keeps the draft and in-flight send', async t => {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    t.after(() => page.close());
    page.setDefaultTimeout(5000);
    await installRenewal(page);
    await page.goto('http://127.0.0.1:' + server.address().port + '/apps/notes/support');
    const input = page.getByRole('textbox', { name: 'Reply to user', exact: true });
    await input.fill('Continue typing');
    await page.evaluate(() => { window.originalOwner = window.owner; });
    await renew(page);
    assert.equal(await page.evaluate(() => window.originalOwner !== window.owner), true);
    await expect(input).toHaveValue('Continue typing');
    await expect(input).toBeFocused();
    await page.evaluate(() => { window.holdSend = true; });
    await input.press('Enter');
    await page.waitForFunction(() => Boolean(window.releaseSend));
    await renew(page);
    await expect(input).toBeDisabled();
    await expect(input).toHaveValue('Continue typing');
    await page.evaluate(() => window.releaseSend());
    await page.getByRole('button', { name: 'Responded 1', exact: true }).click();
    await expect(page.getByText('Continue typing', { exact: true })).toBeVisible();
    await expect(input).toHaveValue('');
    assert.equal(await page.evaluate(() => window.actions.filter(a => a.url?.endsWith('add_support_message')).length), 1);
  });
  await t.test('ticket drafts survive delayed polls and sends, then reset on app or user change', async () => {
    const page = await browser.newPage({ viewport: { width: 820, height: 1000 } });
    page.setDefaultTimeout(5000);
    await page.goto('http://127.0.0.1:' + server.address().port + '/apps/notes/support');
    const first = page.getByRole('textbox', { name: 'Reply to user', exact: true });
    const second = page.getByRole('textbox', { name: 'Reply to second', exact: true });
    await first.fill('Ticket one');
    await page.evaluate(() => {
      window.holdList = true;
      window.dispatchEvent(new Event('focus'));
    });
    await page.waitForFunction(() => Boolean(window.releaseList));
    await page.evaluate(() => {
      window.requests.unshift({ ...window.requests[0], request_id:'other', user_id:'second',
        subject:'Another question', messages:[{role:'user',content:'Second request'}] });
      window.dispatchEvent(new Event('focus'));
    });
    const other = page.getByRole('button', { name:/Another question/ });
    await expect(other).toBeVisible();
    await page.evaluate(() => window.releaseList());
    await expect(first).toHaveValue('Ticket one');
    await other.click();
    await expect(second).toHaveValue('');
    await second.fill('Ticket two');
    await page.getByRole('button', { name:/Account issue/ }).click();
    await expect(first).toHaveValue('Ticket one');
    await page.evaluate(() => { window.holdSend = true; });
    await first.press('Enter');
    await page.waitForFunction(() => Boolean(window.releaseSend));
    await expect(first).toBeDisabled();
    await other.click();
    await expect(second).toHaveValue('Ticket two');
    await page.getByRole('button', { name:/Account issue/ }).click();
    await expect(first).toBeDisabled();
    await expect(first).toHaveValue('Ticket one');
    await expect(page.getByRole('button', { name:'Sending…' })).toBeDisabled();
    await other.click();
    await page.evaluate(() => window.releaseSend());
    await expect(page.getByRole('button', {name:'Responded 1'})).toBeVisible();
    await expect(second).toHaveValue('Ticket two');
    await page.getByRole('button', {name:'Responded 1'}).click();
    await expect(first).toHaveValue('');
    await page.getByRole('button', {name:'Needs reply 1'}).click();
    await expect(second).toHaveValue('Ticket two');
    await page.evaluate(() => {
      window.owner={id:'owner-2'};
      window.renderApp();
    });
    await expect(second).toHaveValue('');
    for (const status of [503, 401, 403]) {
      await second.fill('New user');
      await page.evaluate(status => {
        window.failList = status;
        window.dispatchEvent(new Event('focus'));
      }, status);
      await expect(page.getByRole('alert')).toHaveText('Support Unavailable');
      await expect(second).toHaveCount(0);
      await page.evaluate(() => window.dispatchEvent(new Event('focus')));
      await expect(second).toHaveValue(status === 503 ? 'New user' : '');
    }
    await second.fill('Only for this app');
    await page.evaluate(() => {
      for (const request of window.requests) request.subject_app_id='other-app';
      history.pushState({}, '', '/apps/other-app/support');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await expect(page.getByText(/support chats for other-app/)).toBeVisible();
    await expect(second).toHaveValue('');
    const writes = await page.evaluate(() => window.actions.filter(a => a.url?.endsWith('add_support_message')));
    assert.deepEqual(writes.map(a => a.params), [{request_id:'ticket',message:'Ticket one'}]);
    await page.close();
  });
  for (const width of [360, 390, 768, 820, 1023, 1440]) {
    for (const route of ['/me?tab=support-tickets&request_id=ticket', '/apps/notes/support']) {
      await t.test(`${width}px ${route}`, async () => {
        const page = await browser.newPage({ viewport: { width, height: 900 } });
        page.setDefaultTimeout(5000);
        await page.goto(`http://127.0.0.1:${server.address().port}${route}`);
        if (route.startsWith('/apps/')) {
          await page.getByRole('button', { name: /^All / }).click();
          await page.evaluate(() => {
            window.requests[0].messages = Array.from({ length: 100 }, (_, i) => ({role:'user',content:'Earlier message ' + i}));
            window.dispatchEvent(new Event('focus'));
          });
          await expect(page.getByText('Earlier message 99', { exact: true })).toBeInViewport();
        }
        const input = page.locator('textarea');
        await expect(input).toBeInViewport({ ratio: 1 });
        const bounds = await input.boundingBox();
        assert.ok(bounds.width > 120, `reply width ${bounds.width}px must remain usable`);
        assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= width);
        if (route.startsWith('/apps/')) {
          await page.evaluate(() => { window.failNext = true; });
          await input.fill('Draft before retry');
          await input.press('Enter');
          await expect(page.getByRole('alert')).toContainText('Try again');
          await expect(input).toHaveValue('Draft before retry');
        }
        await input.fill('Usable support reply');
        await page.getByRole('button', { name: 'Send', exact: true }).click();
        await expect(page.getByText('Usable support reply', { exact: true })).toBeVisible();
        if (route.startsWith('/apps/')) {
          await expect(input).toHaveValue('');
          await page.getByRole('button', { name: 'Responded 1', exact: true }).click();
          await input.fill('One more thing');
          await input.press('Enter');
          await expect(page.getByText('One more thing', { exact: true })).toBeVisible();
          await expect(input).toHaveValue('');
        }
        const actions = await page.evaluate(() => window.actions);
        assert.ok(actions.some(action => action.params?.request_id === 'ticket' && action.params?.message === 'Usable support reply'));
        await page.close();
      });
    }
  }
});
