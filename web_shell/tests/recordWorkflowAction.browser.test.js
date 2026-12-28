import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import tailwindcss from '@tailwindcss/postcss';
import { build } from 'esbuild';
import postcss from 'postcss';
import { reactAlias } from './artifactPreviewFixture.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ui = path.resolve(shell, '../chat-ui/src');

// Supply the host context and theme. Keep the actual button, modal, WorkflowChat,
// API adapter, websocket connection and transcript together under StrictMode.
async function renderBundle({ editor = false } = {}) {
  const action = JSON.stringify(path.join(ui, 'components/chat/RecordWorkflowAction.jsx'));
  const host = {
    '@mozaiks/chat-ui': `export {useRecordSelection} from ${action};`,
    '../../context/ChatUIContext': `
      export const useChatUI = () => ({user:{id:window.viewer || 'viewer'},config:{chat:{defaultAppId:'example'}},
        uiToolRenderer: event => event.payload?.title});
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
      import {RecordWorkflowAction,useRecordSelection} from ${action};
      import {useRecordEditor} from ${JSON.stringify(path.resolve(shell, '../factory_app/workflows/AppGenerator/tools/record_editor.js'))};
      import ${JSON.stringify(path.join(ui, 'styles/chatShell.css'))};
      function useEditor(rows, field, collection) {
        const editor = useRecordEditor(rows, field, collection, {title:''});
        window.editor = editor;
        return [editor.selectedRecord, editor.setSelectedRecord];
      }
      function Example() {
        const [rows,setRows] = useState([]);
        const [reloading,setReloading] = useState(false);
        const [selection,select] = ${editor ? 'useEditor' : 'useRecordSelection'}(rows,'entry_id','notes.entries');
        window.selectRecord = select;
        window.replaceRows = setRows;
        React.useEffect(() => {
          if (window.defaultFirst && !selection && rows[0]) select(rows[0]);
        },[rows[0]?.entry_id,selection?.entry_id]);
        React.useEffect(() => {
          if (${editor}) return;
          let active = true;
          fetch('/rows').then(r => r.json()).then(data => { if (active) setRows(data); });
          return () => { active = false; };
        },[]);
        React.useEffect(() => {
          if (!selection || !window.listRows) return;
          const fresh = window.listRows();
          if (!fresh) return;
          setReloading(true);
          Promise.resolve(fresh).then(list => {
            setRows(list);
            select(list.find(row => row.entry_id === selection.entry_id) ?? null);
            setReloading(false);
          });
        },[selection,select]);
        if (reloading) return <span>Reloading list</span>;
        return <>
          {window.defaultFirst && rows[0] && <button onClick={() => select(rows[0])}>Choose first</button>}
          <span data-testid="selection">{selection?.title}</span>
          <RecordWorkflowAction workflow="Summarize" label="Summarize record"
            fields={['title','count','closed']} record={selection} recordKeyField="entry_id"/>
        </>;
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
  const from = path.join(shell, 'styles.css');
  const sources = ['components/chat', 'ui/base', 'ui/primitives']
    .map(dir => '@source "' + path.join(ui, dir).replaceAll('\\','/') + '";').join('\n');
  const styles = await postcss([tailwindcss()]).process(await fs.readFile(from, 'utf8') + '\n' + sources, {from});
  return {
    script: bundle.outputFiles.find(file => file.path.endsWith('.js')).text,
    css: styles.css + bundle.outputFiles.find(file => file.path.endsWith('.css')).text,
  };
}

async function startRecordFixture(t, options) {
  const {script,css} = await renderBundle(options);
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const starts = [], sockets = [], closed = [], errors = [], sent = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== 'http://localhost') return route.abort();
    if (url.pathname === '/') return route.fulfill({contentType:'text/html',
      body:'<!doctype html><link rel="stylesheet" href="/fixture.css"><div id="root"></div><script type="module" src="/fixture.js"></script>'});
    if (url.pathname === '/rows') return route.fulfill({json:[]});
    if (url.pathname === '/fixture.css') return route.fulfill({contentType:'text/css',body:css});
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
    sockets.push(ws);
    ws.onMessage(message => sent.push(JSON.parse(message).type));
    ws.onClose(() => closed.push(ws.url()));
    const room = sockets.length;
    ws.send(JSON.stringify({type:'chat.text',chat_id:'room-' + room,
      data:{agent:'Reporter',content:'Summary for ' + starts[room-1]?.context_variables.title}}));
  });
  await page.goto('http://localhost/');
  const button = page.getByRole('button',{name:'Summarize record'});
  await expect(button).toBeVisible();
  const dialog = page.getByRole('dialog');
  const select = row => page.evaluate(value => window.selectRecord(value), row);
  const emit = (type,data) => sockets.at(-1).send(JSON.stringify({type,chat_id:'room-' + sockets.length,data}));
  return {page,button,dialog,select,starts,sockets,closed,errors,sent,emit};
}

test('a record action opens one fresh conversation per click with only selected values', async t => {
  const {page,button,dialog,select,starts,sockets,closed,errors,sent} = await startRecordFixture(t);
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
    assert.equal(new URL(sockets[i].url()).pathname,'/ws/Summarize/example/room-' + (i+1) + '/viewer');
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
  assert.equal(new URL(sockets[2].url()).pathname,'/ws/Summarize/example/room-3/viewer');
  await select({entry_id:'another-private',title:'Revised',count:1,closed:true});
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => closed.length).toBe(3);
  assert.equal(sockets.length,3);
  assert.equal(starts.length,3);
  assert.ok(!sent.includes('user.input.submit'));
  assert.deepEqual(errors,[]);
});

test('a selection-dependent list settles after save and still applies real revisions', async t => {
  const {page,select,button,starts} = await startRecordFixture(t);
  const row = {entry_id:'saved',title:'Saved',count:1,closed:false,details:{tags:['active'],year:2026}};
  await page.evaluate(saved => {
    window.saved = {...saved,details:{year:2026,tags:['active']}};
    window.reads = 0;
    // Bound the faulty feedback loop so a regression fails without hanging the browser.
    window.listRows = () => ++window.reads <= 5 ? [structuredClone(window.saved)] : null;
  },row);
  await select(row);
  const selected = page.getByTestId('selection');
  await expect(selected).toHaveText('Saved');
  const reads = () => page.evaluate(() => window.reads);
  await expect.poll(reads).toBeGreaterThan(0);
  assert.equal(await reads(),1);
  await page.evaluate(() => {
    window.saved.title = 'Latest';
    window.selectRecord(old => ({...old,title:'Revising'}));
  });
  await expect(selected).toHaveText('Latest');
  await expect.poll(reads).toBeGreaterThanOrEqual(3);
  assert.equal(await reads(),3);
  await select(null);
  await expect(button).toBeDisabled();
  assert.equal(starts.length,0);
});

test('a completed answer is read after refresh without a new chat or a second start', async t => {
  const {page,button,dialog,select,starts,sockets,emit,errors} = await startRecordFixture(t);
  const row = {entry_id:'private-id',title:'Private draft',count:1,closed:false,updated_at:'2026-12-18T05:20:26.503+00:00'};
  const previous = page.getByRole('button',{name:'View last answer'});
  const reply = 'Review the **changed** claim.';
  const reads = [];
  let serverAnswer = reply;
  await page.route('**/api/chats/answer/**', route => {
    const req = route.request();
    reads.push([req.method(),new URL(req.url()).pathname,req.headers()['x-mozaiks-answer-sha256']]);
    return route.fulfill({json:{chat_id:'room-1',workflow_name:'Summarize',answer:serverAnswer}});
  });
  await select(row);
  await button.click();
  await expect(dialog).toContainText('Summary for Private draft');
  emit('chat.text',{agent:'Reviewer',content:reply});
  await expect(dialog).toContainText('Review the changed claim.');
  emit('chat.run_complete',{status:'completed',run_completed:true});
  await expect(dialog.getByText('Conversation ended.')).toBeVisible();
  await expect(page.getByText('View last answer',{exact:true})).toBeAttached();
  const storage = await page.evaluate(() => JSON.stringify(sessionStorage));
  assert.doesNotMatch(storage,/private-id|Private draft|changed|viewer/);
  // No user selection or modal click after refresh. The authorized
  // list returns two similar rows and MongoDB's longer UTC spelling.
  const rows = [{...row,entry_id:'decoy',title:'Another draft'},
    {...row,updated_at:'2026-12-18T05:20:26.503000+00:00'}];
  await page.route('**/rows', route => route.fulfill({json:rows}));
  // The page hides its details while reloading the same rows after selection.
  const echo = await page.addInitScript(() => {
    window.defaultFirst = true;
    window.listRows = () => {
      delete window.listRows;
      return fetch('/rows').then(r => r.json());
    };
  });
  await page.reload();
  await echo.dispose();
  await expect(page.getByTestId('selection')).toHaveText(row.title);
  await expect(dialog.getByRole('region',{name:'Last answer'})).toContainText('Review the changed claim.');
  assert.equal(reads.length,1);
  assert.deepEqual(reads[0].slice(0,2),['GET','/api/chats/answer/example/Summarize/room-1']);
  assert.match(reads[0][2],/^[a-f0-9]{64}$/);
  await dialog.getByRole('button',{name:'Close'}).click();
  await page.reload();
  await expect(previous).toBeVisible();
  await expect(dialog).toHaveCount(0);
  assert.equal(reads.length,1);
  await previous.click();
  await expect(dialog.getByRole('region',{name:'Last answer'})).toContainText('Review the changed claim.');
  rows.pop();
  await page.reload();
  await expect(button).toBeDisabled();
  await select(row);
  await expect(previous).toBeVisible();
  await expect(dialog).toHaveCount(0);
  assert.equal(reads.length,2);
  for (const change of [{entry_id:'other'}, {title:'Different'}, {updated_at:'v2'},
    {updated_at:'2026-12-18T05:20:26.503001+00:00'}]) {
    await select({...row,...change});
    await expect(dialog).toHaveCount(0);
    await expect(previous).toHaveCount(0);
    await select(row);
    await expect(previous).toBeVisible();
  }
  serverAnswer = 'Wrong record';
  await previous.click();
  await expect(dialog.getByRole('alert')).toContainText('unavailable');
  await expect(dialog).not.toContainText(serverAnswer);
  // Model the host rerender when its viewer changes, independently of any selection.
  await page.evaluate(() => { window.viewer = 'other'; window.replaceRows([]); });
  await expect(button).toBeDisabled();
  await expect(dialog).toHaveCount(0);
  await select({...row});
  await expect(button).toBeEnabled();
  await expect(dialog).toHaveCount(0);
  await expect(previous).toHaveCount(0);
  assert.equal(starts.length,1);
  assert.equal(sockets.length,1);
  assert.equal(reads.length,3);
  assert.deepEqual(errors,[]);
});

test('a first-row default waits for restoration but never overrides a click or clear', async t => {
  const {page,select,starts} = await startRecordFixture(t);
  const first = {entry_id:'1',title:'First',count:1,closed:false};
  const second = {...first,entry_id:'2',title:'Second'};
  const selected = page.getByTestId('selection');
  const stored = () => page.evaluate(() => Object.entries(sessionStorage)
    .find(([key]) => key.startsWith('mozaiks:selection:'))?.[1]);
  await select(second);
  await expect.poll(stored).toBeTruthy();
  const previous = await stored();
  await page.route('**/rows',route => route.fulfill({json:[first,second]}));
  const pause = await page.addInitScript(() => {
    window.defaultFirst = true;
    const digest = crypto.subtle.digest.bind(crypto.subtle);
    const wait = new Promise(resolve => { window.finishLookup = resolve; });
    window.lookups = 0;
    crypto.subtle.digest = async (...args) => {
      window.lookups++;
      await wait;
      return digest(...args);
    };
  });
  const reload = async () => {
    await page.reload();
    await page.waitForFunction(() => window.lookups > 0);
    await expect(selected).toBeEmpty();
  };
  await reload();
  await page.getByRole('button',{name:'Choose first'}).click();
  await expect(selected).toHaveText(first.title);
  await page.evaluate(() => window.finishLookup());
  await expect.poll(stored).not.toBe(previous);
  await expect(selected).toHaveText(first.title);
  await reload();
  await select(null);
  await page.evaluate(() => window.finishLookup());
  await expect.poll(stored).toBeUndefined();
  await expect(selected).toBeEmpty();
  await reload();
  await page.evaluate(row => window.replaceRows([row]),{...first,title:'Fresh'});
  await page.waitForFunction(() => window.lookups > 1);
  await page.evaluate(() => window.finishLookup());
  await expect(selected).toHaveText('Fresh');
  await pause.dispose();
  await page.addInitScript(() => {
    window.defaultFirst = true;
    Storage.prototype.getItem = () => { throw new Error('unavailable'); };
  });
  await page.reload();
  await expect(selected).toHaveText(first.title);
  assert.equal(starts.length,0);
});

test('generated editor follows authorized list changes and pins the version a draft started from', async t => {
  const {page,button,select,errors,starts} = await startRecordFixture(t, {editor:true});
  const selected = page.getByTestId('selection');
  const list = rows => page.evaluate(async rows => {
    window.replaceRows(rows);
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, rows);
  const snapshot = () => page.evaluate(() => [
    window.editor.mode, window.editor.selectedRecord?.updated_at ?? null, window.editor.draft.title,
  ]);
  const original = {entry_id:0,title:'First',updated_at:'v1',count:1,closed:false};
  await list([original]);
  await select(original);
  await expect(selected).toHaveText('First');
  const changed = {...original,title:'Updated',updated_at:'v2'};
  await list([changed]);
  await expect(selected).toHaveText('Updated');
  assert.deepEqual(await snapshot(), ['edit','v2','Updated']);
  await page.evaluate(() => { window.clean = window.editor; });
  await list([changed]);
  assert.ok(await page.evaluate(() =>
    window.clean.selectedRecord === window.editor.selectedRecord && window.clean.setSelectedRecord === window.selectRecord));

  await page.evaluate(() => window.editor.setDraft({title:'My draft'}));
  await list([{...original,title:'Concurrent change',updated_at:'v3'}]);
  assert.deepEqual(await snapshot(), ['edit','v2','My draft']);
  await list([]);
  await expect(button).toBeDisabled();
  assert.deepEqual(await snapshot(), ['create',null,'']);
  await list([changed]);
  await expect(selected).toBeEmpty();

  // A write response arrives before the list request returns.
  const created = {...original,entry_id:1,title:'Created'};
  await select(created);
  await expect(selected).toHaveText('Created');
  await list([changed, {...created,title:'Newly read',updated_at:'v2'}]);
  assert.deepEqual(await snapshot(), ['edit','v2','Newly read']);
  await list([created,created]);
  await expect(selected).toBeEmpty();
  assert.deepEqual(errors,[]);
  assert.equal(starts.length,0);
});

test('selection restoration ignores missing, ambiguous and unauthorized rows and respects a clear', async t => {
  const {page,button,select,starts,sockets} = await startRecordFixture(t);
  const row = {entry_id:0,title:'Saved',count:1,closed:false};
  const selected = page.getByTestId('selection');
  const savedCount = () => page.evaluate(() => Object.keys(sessionStorage)
    .filter(key => key.startsWith('mozaiks:selection:')).length);
  await select(row);
  await expect.poll(savedCount).toBe(1);
  let rows = [{...row,entry_id:'0'}];
  await page.route('**/rows', route => route.fulfill({json:rows}));
  // Wait for the real scope lookup and all row comparisons, not the
  // initial disabled state while the page is still waiting for its list.
  await page.addInitScript(() => {
    window.viewer = location.search ? 'another' : 'viewer';
    window.digests = 0;
    const digest = crypto.subtle.digest.bind(crypto.subtle);
    crypto.subtle.digest = async (...args) => {
      const hash = await digest(...args);
      window.digests++;
      return hash;
    };
  });
  async function expectNoSelection(comparisons) {
    await expect.poll(() => page.evaluate(() => window.digests)).toBeGreaterThanOrEqual(1 + comparisons);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(selected).toBeEmpty();
    await expect(button).toBeDisabled();
  }
  await page.reload();
  await expectNoSelection(1);
  rows = [row,row];
  await page.reload();
  await expectNoSelection(2);
  rows = [row];
  await page.goto('http://localhost/?other');
  await expectNoSelection(0);
  await page.goto('http://localhost/');
  await expect(selected).toHaveText(row.title);
  await select({...row});
  await page.evaluate(fresh => window.replaceRows([fresh]), {...row,title:'Updated'});
  await expect(selected).toHaveText('Updated');
  await page.evaluate(() => window.replaceRows([]));
  await expect(selected).toBeEmpty();
  await expect(button).toBeDisabled();
  await select(row);
  await select(null);
  await expect.poll(savedCount).toBe(0);
  await page.reload();
  await expectNoSelection(0);
  assert.equal(starts.length + sockets.length,0);
});

test('a completed record report opens at its first finding without hiding the last one', async t => {
  const {page,button,dialog,select,emit,errors} = await startRecordFixture(t);
  await select({entry_id:'a',title:'Review',count:1,closed:false});
  const transcript = dialog.getByRole('region',{name:'Summarize record'});
  const toggle = dialog.getByRole('button',{name:'View workflow output'});
  for (const width of [1440,390]) {
    await page.setViewportSize({width,height:844});
    await button.click();
    await expect(transcript).toContainText('Summary for Review');
    const content = '**First finding**\n\n' + 'This claim needs supporting evidence.\n\n'.repeat(32) + '**Last finding**';
    const report = {agent:'Reviewer',stream_id:'reply',content};
    emit('chat.stream_chunk',{...report,chunk_seq:0});
    const first = transcript.getByText('First finding',{exact:true});
    const last = transcript.getByText('Last finding',{exact:true});
    await expect(last).toBeInViewport();
    await expect(first).not.toBeInViewport();
    emit('chat.stream_end',report);
    emit('chat.run_complete',{status:'completed',run_completed:true});
    await expect(dialog.getByText('Conversation ended.')).toBeVisible();
    await expect(dialog.getByRole('textbox')).toHaveCount(0);
    await expect(first).toBeInViewport({ratio:1});
    await expect(toggle).toHaveCount(0);
    await transcript.press('End');
    await expect(last).toBeInViewport({ratio:1});
    await dialog.getByRole('button',{name:'Close'}).click();
  }
  assert.deepEqual(errors,[]);
});

test('a record dialog retains real artifacts and respects a reader who scrolled back', async t => {
  const {page,button,dialog,select,emit,errors} = await startRecordFixture(t);
  await page.setViewportSize({width:390,height:844});
  await select({entry_id:'b',title:'Draft',count:1,closed:false});
  await button.click();
  const transcript = dialog.getByRole('region',{name:'Summarize record'});
  const toggle = dialog.getByRole('button',{name:'View workflow output'});
  await expect(transcript).toContainText('Summary for Draft');
  await expect(toggle).toHaveCount(0);
  emit('chat.tool_call',{tool_call_id:'report-1',tool_name:'Report',display:'artifact',payload:{title:'Evidence table'}});
  const artifact = dialog.getByRole('region',{name:'Artifact output stream'});
  await expect(artifact).toContainText('Evidence table');
  await dialog.getByRole('button',{name:'Collapse artifact workspace'}).click();
  await toggle.click();
  await expect(artifact).toContainText('Evidence table');
  emit('chat.ui.dismiss',{tool_call_id:'report-1'});
  await expect(toggle).toHaveCount(0);
  await expect(artifact).toHaveCount(0);
  emit('chat.run_complete',{run_completed:false,awaiting_user_input:true});
  await expect(dialog.getByRole('textbox')).toBeEnabled();
  await dialog.getByRole('textbox').fill('Keep this unsent note');
  const report = {agent:'Reviewer',stream_id:'reply',content:'A claim to review.\n\n'.repeat(45)};
  emit('chat.stream_chunk',{...report,chunk_seq:0});
  await expect.poll(() => transcript.evaluate(log => log.scrollTop)).toBeGreaterThan(100);
  await transcript.evaluate(log => { log.scrollTop = 0; });
  await expect(dialog.getByRole('button',{name:'View latest reply'})).toBeVisible();
  emit('chat.stream_end',report);
  emit('chat.run_complete',{status:'completed',run_completed:true});
  await expect(dialog.getByText('Conversation ended.')).toBeVisible();
  await expect(transcript.getByText('Summary for Draft')).toBeInViewport();
  await expect(dialog.getByRole('textbox')).toHaveValue('Keep this unsent note');
  assert.deepEqual(errors,[]);
});
