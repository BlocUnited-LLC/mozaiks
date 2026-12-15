import assert from 'node:assert/strict';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { build } from 'esbuild';
import { reactAlias } from './artifactPreviewFixture.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ui = path.resolve(shell, '../chat-ui/src');

// Supply the host context and theme. Keep the actual button, modal, WorkflowChat,
// API adapter, websocket connection and transcript together under StrictMode.
async function renderBundle() {
  const host = {
    '../../context/ChatUIContext': `
      export const useChatUI = () => ({user:{id:'viewer'},config:{chat:{defaultAppId:'example'}}});
      export const useOptionalChatUI = useChatUI;`,
    '../../pages/hooks': `export {useChatWebSocket} from ${JSON.stringify(path.join(ui, 'pages/hooks/useChatWebSocket.js'))}`,
    '../../styles/useTheme': `
      import {DEFAULT_THEME} from ${JSON.stringify(path.join(ui, 'styles/themeProvider.js'))};
      export const useTheme = () => ({theme:DEFAULT_THEME,loading:false});`,
    '../../utils/resolveWorkflow': 'export default name => name;',
    '../utils/resolveWorkflow': 'export default name => name;',
    '../../config': 'export default {get: () => null};',
    '../config': 'export default {get: () => null};',
    '../config/workflowConfig': 'export default {};',
    '../platform/index.js': 'export default {storage:localStorage, getAccessToken:()=>null, resolveHttpUrl:()=>location.origin};',
    '../../platform/index.js': 'export default {getAccessToken: () => null};',
    '../../primitives/PrimitiveRenderer': 'export default () => null;',
    '../../core/ui/ShellUIToolRenderer': 'export default () => null;',
  };
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React, {useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import {RecordWorkflowAction} from ${JSON.stringify(path.join(ui, 'components/chat/RecordWorkflowAction.jsx'))};
      function Example() {
        const [selection, select] = useState(null);
        window.selectRecord = select;
        return <RecordWorkflowAction workflow="Summarize" label="Summarize record"
          fields={['title','count','closed']} record={selection} recordKeyField="entry_id"/>;
      }
      createRoot(document.getElementById('root')).render(<React.StrictMode><Example/></React.StrictMode>);
    ` },
    bundle: true, write: false, outfile: 'fixture.js', format: 'esm', jsx: 'automatic',
    loader: {'.js':'jsx', '.png':'dataurl'}, define: {'process.env.NODE_ENV':'"development"'},
    alias: {...reactAlias, 'react-router-dom':path.join(shell,'node_modules/react-router-dom')},
    nodePaths: [path.join(shell, 'node_modules')],
    plugins: [{name:'host', setup(builder) {
      builder.onResolve({filter:/.*/}, args => Object.hasOwn(host,args.path) ? {path:args.path,namespace:'host'} : undefined);
      builder.onLoad({filter:/.*/,namespace:'host'}, args => ({contents:host[args.path],resolveDir:shell,loader:'jsx'}));
    }}],
  });
  return bundle.outputFiles.find(file => file.path.endsWith('.js')).text;
}

test('a record action opens one fresh conversation per click with only selected values', async t => {
  const script = await renderBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const starts = [], sockets = [], closed = [], errors = [], sent = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== 'http://fixture.test') return route.abort();
    if (url.pathname === '/') return route.fulfill({contentType:'text/html',
      body:'<!doctype html><div id="root"></div><script type="module" src="/fixture.js"></script>'});
    if (url.pathname === '/fixture.js') return route.fulfill({contentType:'text/javascript',body:script});
    if (url.pathname === '/api/chats/example/Summarize/start' && request.method() === 'POST') {
      starts.push(request.postDataJSON());
      return route.fulfill({json:{chat_id:'room-' + starts.length}});
    }
    if (url.pathname === '/api/workflows/Summarize/transport') return route.fulfill({json:{transport:'websocket'}});
    if (url.pathname.startsWith('/api/chats/model/')) return route.fulfill({json:{models:[],locked:true}});
    if (request.method() === 'HEAD' && url.pathname.startsWith('/fonts/')) return route.fulfill({status:200});
    if (request.method() !== 'GET') errors.push(request.method() + ' ' + url.pathname);
    return route.fulfill({status:404});
  });
  await page.routeWebSocket(/.*/, ws => {
    sockets.push(ws.url());
    ws.onMessage(message => sent.push(JSON.parse(message).type));
    ws.onClose(() => closed.push(ws.url()));
    const room = sockets.length;
    ws.send(JSON.stringify({type:'chat.text',chat_id:'room-' + room,
      data:{agent:'Reporter',content:'Summary for ' + starts[room-1]?.context_variables.title}}));
  });
  await page.goto('http://fixture.test/');
  const button = page.getByRole('button',{name:'Summarize record'});
  const dialog = page.getByRole('dialog');
  const select = row => page.evaluate(value => window.selectRecord(value), row);
  await expect(button).toBeDisabled();
  await select({entry_id:'a',title:'Missing fields',closed:null});
  await expect(button).toHaveAccessibleDescription(/count, closed/);
  await expect(page.getByRole('status')).toBeVisible();
  await expect(button).toBeDisabled();
  await select({title:'Unsaved',count:0,closed:false});
  await expect(button).toHaveAccessibleDescription(/saved record/);
  await expect(button).toBeDisabled();
  for (const [i,title] of ['Morning','Evening'].entries()) {
    const fields = {title,count:i,closed:!!i};
    await select({...fields,entry_id:'private',notes:'unselected',user_id:'ignored',app_id:'ignored'});
    await expect(button).toBeEnabled();
    assert.equal(starts.length,i);
    await button.click();
    await expect(dialog.getByText('Summary for ' + title)).toBeVisible();
    if (i === 1) await expect(dialog.getByText('Summary for Morning')).toHaveCount(0);
    assert.equal(starts.length,i+1);
    assert.deepEqual(starts[i].context_variables,fields);
    assert.equal(starts[i].force_new,true);
    assert.equal(starts[i].user_id,'viewer');
    assert.equal(new URL(sockets[i]).pathname,'/ws/Summarize/example/room-' + (i+1) + '/viewer');
    if (i === 0) await dialog.getByRole('button',{name:'Close'}).click();
    else {
      await select({...fields,entry_id:'private',notes:'updated'});
      await expect(dialog).toBeVisible();
      await select({...fields,entry_id:'another-private'});
    }
    await expect(dialog).toHaveCount(0);
    await expect.poll(() => closed.length).toBe(i+1);
  }
  await button.click();
  await expect(dialog.getByText('Summary for Evening')).toBeVisible();
  assert.deepEqual(starts[2].context_variables,starts[1].context_variables);
  assert.ok(!JSON.stringify(starts).includes('private'));
  assert.equal(new URL(sockets[2]).pathname,'/ws/Summarize/example/room-3/viewer');
  await select({entry_id:'another-private',title:'Revised',count:1,closed:true});
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => closed.length).toBe(3);
  assert.equal(sockets.length,3);
  assert.equal(starts.length,3);
  assert.ok(!sent.includes('user.input.submit'));
  assert.deepEqual(errors,[]);
});
