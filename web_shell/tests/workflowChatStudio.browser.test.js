import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { build } from 'esbuild';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';
import { reactAlias } from './artifactPreviewFixture.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ui = path.resolve(shell, '../chat-ui/src');

async function startWorkflowFixture(t, {localCanvas = false, viewport, advisor = null, chooseRunModel = false, catalogFailure = false, permissionsReview = false,
  modelCatalog = {default:'gemini', models:[{id:'gemini',label:'Gemini'},{id:'openai',label:'OpenAI'}]}} = {}) {
  const boundaries = {
    '../../adapters/api': `export {authFetch} from ${JSON.stringify(path.join(ui,'adapters/api.js'))};
    export class WebSocketApiAdapter {
      constructor(config) { this.config = config; }
      async startChat(app, wf, user, {signal}, context, trigger, options) {
        window.starts.push({app, wf, user, context, options, token:this.config.getAccessToken()});
        if (window.failStart) { window.failStart = false; return {success:false, detail:'Could not start.'}; }
        return {chat_id: 'private-' + context.id};
      }
      async getWorkflowTransport() { return {transport:'websocket'}; }
      getHttpBaseUrl() { return window.location.origin; }
      createWebSocketConnection(app, user, callbacks, workflow, chat, options) {
        window.channels[chat] = callbacks;
        window.sockets.push({chat,options,token:this.config.getAccessToken()});
        if (window.failNextSocket) {
          window.failNextSocket=false;
          queueMicrotask(() => callbacks.onClose({code:1006}));
        } else queueMicrotask(callbacks.onOpen);
        return {send(message){ window.actions.push(message); },close(){ window.closedChats.push(chat); }};
      }
      async sendMessageToWorkflow(text,app,user,workflow,chat,context) {
        window.sent.push({text,context,token:this.config.getAccessToken()}); return !window.failSend;
      }
    }`,
    '../../pages/hooks': `export {useChatWebSocket} from ${JSON.stringify(path.join(ui,'pages/hooks/useChatWebSocket.js'))}`,
    '../../utils/resolveWorkflow': 'export default value => value;',
    '../../config': 'export default {get: () => null};',
    '../config': 'export default {get: () => null};',
    '../config/workflowConfig': 'export default {};',
    '../utils/resolveWorkflow': 'export default value => value;',
    '../platform/index.js': 'export default {getAccessToken: () => null, resolveHttpUrl: () => window.location.origin};',
    '../../platform/index.js': 'export default {getAccessToken: () => null, storage: localStorage};',
    '../../styles/useTheme': `
      import {DEFAULT_THEME} from ${JSON.stringify(path.join(ui,'styles/themeProvider.js'))};
      const theme = {...DEFAULT_THEME,colors:{...DEFAULT_THEME.colors,primary:{...DEFAULT_THEME.colors.primary,main:'#346849'}},
        branding:{...DEFAULT_THEME.branding,name:'Host app',logo:'/host-mark.svg',chatbackgroundImage:'/space.svg'}};
      export const useTheme = (appId,options) => {
        window.themeScope = {appId, applyToDocument:options?.applyToDocument};
        return {theme, loading:false};
      };`,
    '../../session/chatSessionStorage': 'export const logChatPersistence=()=>{};',
    '../../context/ChatUIContext': `import React from 'react';
      import ApprovalCard from ${JSON.stringify(path.join(ui,'core/ui/ApprovalCard.js'))};
      function Review({event,onResponse}) {
        return <section><h3>{event.payload.title}</h3>
          <button onClick={()=>onResponse(event.payload.decision || {answer:'approve'})}>Approve review</button></section>;
      }
      export const useChatUI = () => ({uiToolRenderer: (event,onResponse) =>
        event.tool_name === 'StudyReview' ? <Review event={event} onResponse={onResponse}/>
          : event.tool_name === 'save_design_docs_bundle' ? <ApprovalCard payload={event.payload}
              workflowName={event.workflow_name} onResponse={onResponse}/> : null});
      export const useOptionalChatUI = useChatUI;`,
    '../../primitives/PrimitiveRenderer': 'export default () => null;',
    '../../core/ui/ShellUIToolRenderer': 'export default () => null;',
  };
  const bundle = await build({
    stdin: {resolveDir: shell, loader: 'jsx', contents: `
      import React, {useState} from 'react'; import {createRoot} from 'react-dom/client';
      import WorkflowChat from ${JSON.stringify(path.join(ui,'components/chat/WorkflowChat.jsx'))};
      import ${JSON.stringify(path.join(ui,'styles/chatShell.css'))};
      import ArtifactPreviewPane from ${JSON.stringify(path.join(ui,'components/preview/ArtifactPreviewPane.jsx'))};
      window.addressed=[]; window.starts=[]; window.sent=[]; window.results=[]; window.candidates=[]; window.channels={}; window.closedChats=[]; window.sockets=[]; window.actions=[];
      function Example() {
        const [id,setId]=useState('first'); const [draft,setDraft]=useState('');
        const [token,setToken]=useState('test-scope');
        window.select=setId; window.rotateToken=setToken;
        const advisor = ${JSON.stringify(advisor)};
        const [pending, setPending] = useState(false);
        const [rows,setRows]=useState(() => JSON.parse(sessionStorage.getItem('fixture-rows') || '[]'));
        const [blocked,setBlocked]=useState(Boolean(advisor?.blocked));
        window.block=setBlocked; window.lockedForTest=blocked;
        window.lateReply=() => setRows(JSON.parse(sessionStorage.getItem('fixture-rows')));
        const mentions = advisor?.mentions ? {
          messages: rows,
          load: async () => ({options:[{id:window.pairedId || 'oak',label:'Oak'}]}),
          send: async ({option,text,conversationId}) => {
            window.addressed.push([option.id,text,conversationId]);
            await new Promise(resolve=>{window.accept=resolve;});
            const row = {agentName:option.label,conversationId,timestamp:'2026-01-01T00:00:01Z'};
            setRows([{...row,id:'q',role:'user',content:text}]);
            window.reply=() => {
              const saved=[{...row,id:'q',role:'user',content:text},{...row,id:'a',role:'agent',content:'Private answer'}];
              sessionStorage.setItem('fixture-rows',JSON.stringify(saved));
              setRows(saved);
            };
          },
        } : undefined;
        if (advisor) return <WorkflowChat inputBlocked={blocked || pending} mentions={mentions} onLatestMessage={m=>{window.latest=m?.content;}}
          onTurnSettled={advisor.verify ? scope => {
            (window.reviewReads ||= []).push(scope); setPending(window.committed === true);
          } : undefined}
          onArtifact={advisor.workflow ? ()=>{} : undefined} workflow={advisor.workflow || "StudioAdvisor"} appId="studio" userId="owner" freshSession
          initialContext={{id}} existingChatId={advisor.resume ? id : undefined} initialMessage={advisor.message}
          getAccessToken={()=>token} showHeader={false} presentation="studio" brandName="Studio"
          assistantLabel="Studio" composerLabel="Ask Studio" transcriptLabel="Advisor"/>;
        if(location.pathname === '/workflow') return <WorkflowChat workflow={${JSON.stringify(permissionsReview ? "DesignDocs" : "StudyReview")}} appId="orchard"
          userId="owner" brandName="Orchard Kitchen" logo="/orchard-mark.svg" backgroundImage={null}
          initialContext={{id}} getAccessToken={()=>token} chooseRunModel={${JSON.stringify(chooseRunModel)}}
          composerLabel="Study message" transcriptLabel="Study conversation"/>;
        return <><WorkflowChat workflow="DesignHelper" appId="design-app" userId="designer"
          initialContext={{id}} getAccessToken={()=>token} freshSession presentation="studio" brandName="Designer"
          chooseRunModel={${JSON.stringify(chooseRunModel)}}
          composerLabel="Private message" transcriptLabel="Private conversation" showHeader={false}
          onMessage={m=>window.results.push(m.content)} onArtifact={(e,scope)=>{
            window.candidates.push(scope);
            if(scope.afterUserInput) setDraft(e.data.payload.document);
          }}/>
          {draft && <ArtifactPreviewPane documentHtml={draft} title="Design preview"/>}</>;
      }
      createRoot(document.getElementById('root')).render(<React.StrictMode><Example/></React.StrictMode>);
    `},
    bundle: true, write: false, outfile:'fixture.js', format:'esm', jsx: 'automatic', loader: {'.js':'jsx', '.png':'dataurl'},
    alias: {...reactAlias, 'react-router-dom':path.join(shell,'node_modules/react-router-dom')},
    nodePaths: [path.join(shell, 'node_modules')], define: {'process.env.NODE_ENV':'"development"'},
    plugins: [{ name: 'transport', setup(builder) {
      builder.onResolve({filter:/.*/}, args => Object.hasOwn(boundaries,args.path) ? {path:args.path,namespace:'fixture'} : undefined);
      builder.onLoad({filter:/.*/,namespace:'fixture'}, args => ({contents:boundaries[args.path],resolveDir:shell,loader:'jsx'}));
    }}],
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({viewport});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', msg => { if (msg.text().includes('while rendering a different component')) errors.push(msg.text()); });
  const cssPath = path.join(shell,'styles.css');
  const styles = await postcss([tailwindcss()]).process(
    (await fs.readFile(cssPath,'utf8')) + '\n@source "' + path.join(ui,'components/chat').replaceAll('\\','/') + '";', {from:cssPath});
  const componentCss = bundle.outputFiles.find(file => file.path.endsWith('.css'));
  const script = bundle.outputFiles.find(file => file.path.endsWith('.js'));
  const chatModels = new Map();
  const modelOptionRequests = [];
  await page.route('http://fixture.test/**', async route => {
    const url = route.request().url();
    if (url.includes('/api/chats/model-options/')) {
      modelOptionRequests.push({url, headers:route.request().headers()});
      if (catalogFailure) return route.fulfill({status:503});
      return route.fulfill({json:modelCatalog});
    }
    if (url.includes('/api/chats/model/')) {
      const request = route.request();
      if (request.method() === 'PUT') chatModels.set(url, request.postDataJSON().model);
      if (chooseRunModel) {
        const model = await page.evaluate(() => window.starts.at(-1)?.options?.runModel);
        if (model) return route.fulfill({json:{models:[{id:model,label:model === 'openai' ? 'OpenAI' : 'Gemini'}],selected:model,default:model,locked:true}});
      }
      return route.fulfill({json:{models:[{id:'local:small',label:'Small'},{id:'local:large',label:'Large'}],
        selected:chatModels.get(url) || null, default:'local:small', locked:false}});
    }
    if (url.endsWith('/fixture.js')) return route.fulfill({contentType:'text/javascript',body:script.text});
    if (url.endsWith('/fixture.css')) return route.fulfill({contentType:'text/css',body:styles.css + (componentCss?.text || '')});
    if (url.endsWith('.svg')) return route.fulfill({contentType:'image/svg+xml',
      body:'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="12" fill="green"/></svg>'});
    return route.fulfill({contentType:'text/html',body:`<!doctype html><title>Owner portal</title><meta name="viewport" content="width=device-width,initial-scale=1">
      <link rel="stylesheet" href="/fixture.css"><style>:root{--color-primary:#bc1763}html,body,#root{height:100%;margin:0}</style>
      <div id="root"></div><script type="module" src="/fixture.js"></script>`});
  });
  if (advisor) await page.addInitScript(options => {
    if (options.resume) localStorage.setItem('ws_idx_first','31');
    window.failStart = options.failStart;
    window.failSend = options.failSend;
  }, advisor);
  await page.goto(localCanvas ? 'http://fixture.test/workflow' : 'http://fixture.test/studio');
  return {page,errors,modelOptionRequests,allowCatalog:()=>{catalogFailure=false;}};
}

test('an embedded Studio conversation renders the Factory chat and scopes preview events to each user turn', async t => {
  const {page,errors} = await startWorkflowFixture(t);
  const composer = page.getByRole('textbox',{name:'Private message'});
  const send = page.getByRole('button',{name:'Send message'});
  const transcript = page.getByRole('region',{name:'Private conversation'});
  try {
    await page.waitForFunction(() => window.channels?.['private-first']);
  } catch (error) {
    throw new Error(errors.join('\n') || 'The private workflow did not connect', { cause: error });
  }
  const emit = (type, data={}, chat='private-first') => page.evaluate(([chat,type,data]) => window.channels[chat].onMessage({type,data}),[chat,type,data]);
  const interactive = 'document.querySelector("button").onclick = e => { e.currentTarget.textContent = "Saved"; };';
  const document = '<h1>Revised design</h1><button>Save</button><script src="data:text/javascript;base64,' + Buffer.from(interactive).toString('base64') + '"></script>';
  const artifact = id => ({tool_call_id:id,display:'artifact',tool_name:'present_design',payload:{document}});
  await emit('chat.chat_meta',{chat_exists:true,chat_id:'private-first',workflow_name:'DesignHelper',
    last_artifact:artifact('saved-preview')});
  assert.equal(await page.evaluate(()=>window.candidates.length),0);
  await emit('chat.tool_call',artifact('opening'));
  await expect(composer).toBeDisabled();
  await emit('chat.awaiting_reply');
  await composer.fill('Preview a design change.');
  await send.click();
  await expect(composer).toBeDisabled();
  await expect(page.getByText('Designer is replying…')).toBeVisible();
  await emit('chat.text',{agent:'user',content:'Preview a design change.'});
  await emit('chat.stream_chunk',{agent:'Designer',stream_id:'reply',content:'Here is ',chunk_seq:0});
  await emit('chat.stream_end',{agent:'Designer',stream_id:'reply',content:'Here is the design.'});
  await expect(transcript.getByText('Here is the design.')).toBeVisible();
  await expect(transcript.getByText('Preview a design change.')).toHaveCount(1);
  await expect(page.getByText('Designer replied')).toBeVisible();
  await emit('chat.tool_call',artifact('revision'));
  await emit('chat.tool_call',artifact('revision'));
  const outer = page.locator('iframe[title="Design preview"]');
  const inner = outer.contentFrame().locator('iframe');
  await expect(outer).toHaveAttribute('sandbox','allow-scripts');
  await expect(inner).toHaveAttribute('sandbox','allow-scripts');
  await expect(inner.contentFrame().getByRole('heading')).toHaveText('Revised design');
  await expect(page.getByRole('region',{name:'Artifact output stream'})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'View workflow output'})).toHaveCount(0);
  await inner.contentFrame().getByRole('button',{name:'Save'}).click();
  await expect(inner.contentFrame().getByRole('button',{name:'Saved'})).toBeVisible();
  await emit('chat.awaiting_reply');
  await emit('chat.text',{agent:'Designer',content:JSON.stringify({type:'chat.tool_call',data:artifact('quoted')})});
  await page.evaluate(() => window.rotateToken('rotated-scope'));
  await composer.fill('A last edit.');
  await send.click();
  await emit('chat.error',{error_code:'CHAT_BUSY'});
  await expect(composer).toHaveValue('A last edit.');
  await expect(composer).toBeEnabled();
  const state = await page.evaluate(() => ({starts:window.starts, replies:window.results, events:window.candidates, sent:window.sent}));
  assert.equal(state.starts.length,1);
  assert.deepEqual(state.sent.map(message => message.token),['test-scope','rotated-scope']);
  assert.equal(state.starts[0].options.forceNew,true);
  assert.equal(state.starts.at(-1).token,'test-scope');
  assert.deepEqual(state.events, [{chatId:'private-first',afterUserInput:false},{chatId:'private-first',afterUserInput:true}]);
  assert.equal(state.replies.filter(text => text === 'Here is the design.').length,1);

  // A network drop gets one automatic reconnect. If it fails, the retained
  // composer and an explicit reconnect use the current token and same chat.
  await page.evaluate(() => {
    window.failNextSocket=true;
    window.channels['private-first'].onClose({code:1006});
  });
  const reconnect = page.getByRole('button',{name:'Reconnect'});
  await expect(reconnect).toBeVisible();
  await expect(composer).toBeDisabled();
  await expect(composer).toHaveValue('A last edit.');
  await reconnect.click();
  await page.waitForFunction(() => window.sockets.length === 3);
  await emit('chat.awaiting_reply',{replay:true});
  await expect(composer).toBeEnabled();
  assert.deepEqual(await page.evaluate(() => window.sockets.slice(1)), Array(2).fill({
    chat:'private-first',options:{resumeSession:true,suppressHistoryReplay:true},token:'rotated-scope',
  }));
  assert.equal(await page.evaluate(() => window.sent.length),2);

  await send.click();
  await page.evaluate(() => window.channels['private-first'].onClose({code:1006}));
  await page.waitForFunction(() => window.sockets.length === 4);
  await expect(page.getByRole('alert')).toContainText('Delivery of your last message is unconfirmed.');
  await emit('chat.text',{agent:'user',content:'A last edit.',index:3,replay:true});
  await emit('chat.text',{agent:'Designer',content:'Here is the design.',index:2,replay:true});
  await expect(transcript.getByText('A last edit.')).toHaveCount(1);
  await expect(transcript.getByText('Here is the design.')).toHaveCount(1);
  await expect(page.getByRole('alert')).toHaveCount(0);
  await emit('chat.tool_call',{...artifact('missed'),replay:true});
  assert.equal(await page.evaluate(() => window.candidates.at(-1).afterUserInput),false);
  assert.equal(await page.evaluate(() => window.sent.length),3);
  assert.equal(await page.evaluate(() => window.starts.length),1);
  await page.evaluate(() => window.select('second'));
  await page.waitForFunction(() => window.channels['private-second'] && window.closedChats.includes('private-first'));
  await emit('chat.tool_call',artifact('late'));
  assert.equal(await page.evaluate(() => window.candidates.length),3);
  await expect(transcript.getByText('Here is the design.')).toHaveCount(0);
  assert.deepEqual(errors,[]);
});

test('an existing conversation replays from the beginning without a start or an automatic question', async t => {
  const {page,errors} = await startWorkflowFixture(t,{advisor:{resume:true,message:'Never resend this.'}});
  await page.waitForFunction(() => window.channels.first);
  const composer = page.getByRole('textbox',{name:'Ask Studio'});
  await expect(composer).toBeDisabled();
  assert.equal(await page.evaluate(() => localStorage.getItem('ws_idx_first')),null);
  assert.equal(await page.evaluate(() => window.sockets[0].options),undefined);
  await page.evaluate(() => {
    const emit = window.channels.first.onMessage;
    emit({type:'chat.text',data:{index:0,replay:true,agent:'user',content:'My question'}});
    emit({type:'chat.text',data:{index:1,replay:true,agent:'AdvisorAgent',content:'Previous answer'}});
    emit({type:'chat.resume_boundary',data:{chat_id:'first',message_count:2,chat_status:'in_progress'}});
  });
  await expect(composer).toBeEnabled();
  await expect(composer).toHaveAttribute('placeholder', 'Ask Studio…');
  await expect(page.getByRole('group', {name:'Chat status'})).toHaveCount(0);
  await expect(page.getByText('Previous answer')).toBeVisible();
  await page.evaluate(() => window.select('second'));
  await page.waitForFunction(() => window.channels.second && window.closedChats.includes('first'));
  await expect(page.getByText('Previous answer')).toHaveCount(0);
  assert.deepEqual(await page.evaluate(() => [window.starts,window.sent]),[[],[]]);
  assert.deepEqual(errors,[]);
});

test('inline mentions on a resumed advisor stay separate from turns, retries and other chats', async t => {
  const {page,errors} = await startWorkflowFixture(t,{advisor:{resume:true,mentions:true}});
  await page.waitForFunction(() => window.channels.first);
  const trigger = page.getByRole('button',{name:'Mention an agent'});
  const composer = page.getByRole('textbox',{name:'Ask Studio'});
  await expect(trigger).toBeDisabled();
  await page.evaluate(() => {
    const emit=window.channels.first.onMessage;
    emit({type:'chat.text',data:{index:0,replay:true,agent:'AdvisorAgent',content:'Advisor answer',timestamp:'2026-01-01T00:00:00Z'}});
    emit({type:'chat.resume_boundary',data:{chat_id:'first',message_count:1,chat_status:'in_progress'}});
  });
  await expect(trigger).toBeEnabled();
  await composer.fill('Which tree?');
  await trigger.click();
  await composer.press('Escape');
  await expect(composer).toHaveValue('Which tree?');
  await trigger.click();
  const oak=page.getByRole('option',{name:'Oak',exact:true});
  await oak.click();
  await expect(composer).toHaveValue('@Oak Which tree?');
  await page.evaluate(() => { window.pairedId='replacement'; });
  await composer.press('Enter');
  await expect(page.getByText('Choose an available agent with @.')).toBeVisible();
  await expect(composer).toHaveValue('@Oak Which tree?');
  assert.deepEqual(await page.evaluate(() => [window.addressed,window.sent]),[[],[]]);
  await trigger.click();
  await oak.click();
  await composer.press('Enter');
  await page.waitForFunction(() => Boolean(window.accept));
  await page.evaluate(() => window.block(true));
  await page.waitForFunction(() => window.lockedForTest);
  await page.evaluate(() => window.accept());
  await expect(composer).toHaveValue('');
  await expect(composer).toBeDisabled();
  await page.evaluate(() => window.block(false));
  await expect(composer).toBeEnabled();
  await expect(page.getByText('Which tree?',{exact:true})).toBeVisible();
  await page.evaluate(() => window.reply());
  await expect(page.getByText('Private answer',{exact:true})).toBeVisible();
  await expect(page.getByText('Oak',{exact:true})).toBeVisible();
  assert.deepEqual(await page.evaluate(() => [window.addressed,window.starts,window.sent,window.latest]),
    [[['replacement','Which tree?','first']],[],[],'Advisor answer']);
  await page.reload();
  await page.waitForFunction(() => window.channels.first);
  await page.evaluate(() => window.channels.first.onMessage({type:'chat.awaiting_reply'}));
  await expect(composer).toBeEnabled();
  await expect(page.getByText('Private answer',{exact:true})).toHaveCount(1);
  await expect(page.getByText('Oak',{exact:true})).toHaveCount(1);
  assert.deepEqual(await page.evaluate(() => [window.addressed,window.starts,window.sent]),[[],[],[]]);
  await composer.fill('Ordinary follow-up');
  await composer.press('Enter');
  await expect.poll(() => page.evaluate(() => window.sent.map(row=>row.text))).toEqual(['Ordinary follow-up']);
  await page.evaluate(() => window.select('second'));
  await page.waitForFunction(() => window.channels.second && window.closedChats.includes('first'));
  await page.evaluate(() => window.lateReply());
  await expect(page.getByText('Private answer',{exact:true})).toHaveCount(0);
  await expect(page.getByText('Which tree?',{exact:true})).toHaveCount(0);
  assert.deepEqual(errors,[]);
});

test('a submitted first question waits for its invitation and sends once through StrictMode and reconnect', async t => {
  const {page,errors} = await startWorkflowFixture(t,{advisor:{message:'Has my app launched?',blocked:true}});
  await page.waitForFunction(() => window.channels['private-first']);
  const ready = () => page.evaluate(() => window.channels['private-first'].onMessage({type:'chat.awaiting_reply'}));
  await page.evaluate(() => window.channels['private-first'].onMessage({type:'chat.awaiting_reply',data:{chat_id:'wrong'}}));
  assert.equal(await page.evaluate(() => window.sent.length),0);
  await ready();
  await expect(page.getByRole('textbox',{name:'Ask Studio'})).toBeDisabled();
  assert.deepEqual(await page.evaluate(() => window.sent),[]);
  await page.evaluate(() => window.block(false));
  await page.waitForFunction(() => window.sent.length === 1);
  await page.evaluate(() => {
    window.rotateToken('next');
    window.channels['private-first'].onClose({code:1006});
  });
  await page.waitForFunction(() => window.sockets.length === 2);
  await ready();
  await expect(page.getByRole('textbox',{name:'Ask Studio'})).toBeEnabled();
  assert.deepEqual(await page.evaluate(() => [window.starts.length,window.sent.map(s => s.text)]),[1,['Has my app launched?']]);
  assert.deepEqual(errors,[]);
});

test('startup and delivery failures leave the initial question available for explicit retry', async t => {
  const message = 'How much did I earn?';
  const {page,errors} = await startWorkflowFixture(t,{advisor:{message,failStart:true,failSend:true}});
  await expect(page.getByRole('textbox',{name:'Your message'})).toHaveValue(message);
  await page.getByRole('button',{name:'Try again'}).click();
  await page.waitForFunction(() => window.channels['private-first']);
  await page.evaluate(() => window.channels['private-first'].onMessage({type:'chat.awaiting_reply'}));
  await expect(page.getByRole('alert')).toContainText('could not be sent');
  await expect(page.getByRole('textbox',{name:'Ask Studio'})).toHaveValue(message);
  assert.equal(await page.evaluate(() => window.sent.length),1);
  assert.deepEqual(errors,[]);
});

test('opt-in workflow chooses its run model inside the composer before starting', async t => {
  const {page,errors,modelOptionRequests} = await startWorkflowFixture(t, {localCanvas:true, chooseRunModel:true});
  const picker = page.getByRole('combobox', {name:'AI model'});
  const start = page.getByRole('button', {name:'Start', exact:true});
  await expect(picker).toHaveValue('gemini');
  await expect(start).toBeEnabled();
  assert.equal(await page.evaluate(() => window.starts.length), 0);
  await expect(page.getByRole('group', {name:'Chat status'})).toHaveCount(0);
  assert.equal(modelOptionRequests[0].headers.authorization, 'Bearer test-scope');
  assert.equal(modelOptionRequests[0].headers['x-user-id'], 'owner');
  assert.equal(new URL(modelOptionRequests[0].url).pathname, '/api/chats/model-options/orchard/StudyReview');
  assert.equal(await picker.evaluate(node => Boolean(node.closest('form'))), true);
  await picker.selectOption('openai');
  await start.click();
  await page.waitForFunction(() => window.starts.length === 1);
  assert.equal((await page.evaluate(() => window.starts[0].options)).runModel, 'openai');
  await expect(start).toHaveCount(0);
  await expect(page.getByLabel('Run model: OpenAI')).toBeVisible();
  assert.deepEqual(errors, []);
});

test('model catalog failure leaves start disabled until retry succeeds', async t => {
  const {page,allowCatalog} = await startWorkflowFixture(t, {localCanvas:true, chooseRunModel:true, catalogFailure:true});
  const start = page.getByRole('button', {name:'Start', exact:true});
  await expect(page.getByText('Could not load models.')).toBeVisible();
  await expect(start).toBeDisabled();
  assert.equal(await page.evaluate(() => window.starts.length), 0);
  allowCatalog();
  await page.getByRole('button', {name:'Reload models'}).click();
  await expect(page.getByRole('combobox', {name:'AI model'})).toHaveValue('gemini');
  await expect(start).toBeEnabled();
  await page.evaluate(() => {window.failStart = true;});
  await start.click();
  await expect(page.getByRole('alert')).toHaveText('Could not start.');
  await expect(start).toBeEnabled();
  await start.click();
  await page.waitForFunction(() => window.starts.length === 2);
  await expect(start).toHaveCount(0);
});

test('an empty model catalog cannot start a run', async t => {
  const {page} = await startWorkflowFixture(t, {
    localCanvas:true, chooseRunModel:true, modelCatalog:{default:null, models:[]},
  });
  await expect(page.getByText('No models are available.')).toBeVisible();
  await expect(page.getByRole('button', {name:'Start', exact:true})).toBeDisabled();
  assert.equal(await page.evaluate(() => window.starts.length), 0);
});

test('a hidden run picker binds the configured default and keeps the locked label', async t => {
  const {page,errors} = await startWorkflowFixture(t, {
    localCanvas:true, chooseRunModel:true, modelCatalog:{show_model_picker:false, default:'openai',
      models:[{id:'gemini',label:'Gemini'},{id:'openai',label:'OpenAI'}]},
  });
  const start = page.getByRole('button', {name:'Start', exact:true});
  await expect(start).toBeEnabled();
  await expect(page.getByRole('combobox', {name:'AI model'})).toHaveCount(0);
  assert.equal(await page.evaluate(() => window.starts.length), 0);
  await start.click();
  await expect(page.getByLabel('Run model: OpenAI')).toBeVisible();
  assert.deepEqual(await page.evaluate(() => window.starts.map(call => call.options.runModel)), ['openai']);
  assert.deepEqual(errors, []);
});

test('a hidden run picker cannot start without an available configured default', async t => {
  const modelCatalog = {show_model_picker:false, default:'unavailable',
    models:[{id:'gemini',label:'Gemini'},{id:'openai',label:'OpenAI'}]};
  const {page} = await startWorkflowFixture(t, {
    localCanvas:true, chooseRunModel:true, modelCatalog,
  });
  await expect(page.getByText('Configure an available default AI model to start this workflow.')).toBeVisible();
  await expect(page.getByPlaceholder('Start the workflow')).toBeVisible();
  await expect(page.getByRole('combobox', {name:'AI model'})).toHaveCount(0);
  await expect(page.getByRole('button', {name:'Start', exact:true})).toBeDisabled();
  assert.equal(await page.evaluate(() => window.starts.length), 0);
  modelCatalog.default = 'gemini';
  await page.getByRole('button', {name:'Reload models'}).click();
  await expect(page.getByRole('button', {name:'Start', exact:true})).toBeEnabled();
  await expect(page.getByRole('combobox', {name:'AI model'})).toHaveCount(0);
});

test('an OpenAI-only catalog without a default waits for explicit workflow selection', async t => {
  const {page,errors} = await startWorkflowFixture(t, {
    localCanvas:true, chooseRunModel:true, modelCatalog:{default:null, models:[{id:'openai',label:'OpenAI'}]},
  });
  const picker = page.getByRole('combobox', {name:'AI model'});
  const start = page.getByRole('button', {name:'Start', exact:true});
  await expect(picker).toHaveValue('');
  await expect(start).toBeDisabled();
  await start.evaluate(button => button.click());
  assert.equal(await page.evaluate(() => window.starts.length), 0);
  await picker.selectOption('openai');
  await expect(start).toBeEnabled();
  await start.click();
  await expect(page.getByLabel('Run model: OpenAI')).toBeVisible();
  assert.deepEqual(await page.evaluate(() => window.starts.map(call => call.options.runModel)), ['openai']);
  assert.deepEqual(errors, []);
});

for (const model of [{id:'gemini',label:'Gemini'}, {id:'openai',label:'OpenAI'}]) {
  test(`a configured ${model.label} default can start the workflow without a picker`, async t => {
    const {page,errors} = await startWorkflowFixture(t, {
      localCanvas:true, chooseRunModel:true, modelCatalog:{default:model.id, models:[model]},
    });
    const start = page.getByRole('button', {name:'Start', exact:true});
    await expect(start).toBeEnabled();
    await expect(page.getByRole('combobox', {name:'AI model'})).toHaveCount(0);
    await expect(page.getByText('Loading models…')).toHaveCount(0);
    await expect(page.getByPlaceholder('Start the workflow')).toBeVisible();
    await start.click();
    await expect(page.getByLabel(`Run model: ${model.label}`)).toBeVisible();
    assert.deepEqual(await page.evaluate(() => window.starts.map(call => call.options.runModel)), [model.id]);
    assert.deepEqual(errors, []);
  });
}

test('Studio presentation uses the same prestart composer without affecting ordinary auto-start', async t => {
  const {page} = await startWorkflowFixture(t, {chooseRunModel:true, viewport:{width:390,height:844}});
  const picker = page.getByRole('combobox', {name:'AI model'});
  const start = page.getByRole('button', {name:'Start', exact:true});
  await expect(picker).toHaveValue('gemini');
  assert.equal(await page.evaluate(() => window.starts.length), 0);
  assert.equal(await start.evaluate(node => Boolean(node.closest('form'))), true);
  await start.click();
  await page.waitForFunction(() => window.starts.length === 1);
  assert.equal((await page.evaluate(() => window.starts[0].options)).runModel, 'gemini');
  await expect(start).toHaveCount(0);
  await expect(page.getByLabel('Run model: Gemini')).toBeVisible();
});

test('an embedded workflow persists and restores the model under its host token and chat scope', async t => {
  const {page} = await startWorkflowFixture(t, {localCanvas:true});
  const picker = page.getByRole('combobox', {name:'AI model'});
  await expect(picker).toHaveValue('');
  await page.evaluate(() => window.rotateToken('new-owner-token'));
  const written = page.waitForRequest(request => request.method() === 'PUT');
  await picker.selectOption('local:large');
  const request = await written;
  assert.equal(new URL(request.url()).pathname, '/api/chats/model/orchard/StudyReview/private-first');
  assert.equal(request.headers().authorization, 'Bearer new-owner-token');
  assert.equal(request.headers()['x-user-id'], 'owner');
  assert.deepEqual(request.postDataJSON(), {model:'local:large'});
  await expect(picker).toHaveValue('local:large');
  const emit = (type, data = {}) => page.evaluate(([type, data]) => window.channels['private-first'].onMessage({type, data}), [type, data]);
  await emit('chat.awaiting_reply');
  const composer = page.getByRole('textbox', {name:'Study message'});
  await composer.fill('Compare the heatmaps.');
  await page.getByRole('button', {name:'Send message'}).click();
  await emit('chat.error', {error_code:'WORKFLOW_MODEL_UNAVAILABLE', message:'Choose an available model.'});
  await expect(page.getByRole('alert')).toHaveText('Choose an available model.');
  await expect(composer).toHaveValue('Compare the heatmaps.');
  await expect(page.getByRole('region', {name:'Artifact output stream'})).toBeVisible();
  await expect(picker).toBeEnabled();
  await picker.selectOption('');
  await expect(picker).toHaveValue('');
  await picker.selectOption('local:large');
  await expect(picker).toHaveValue('local:large');
  await page.evaluate(() => window.select('second'));
  await expect(picker).toHaveValue('');
  await page.reload();
  await expect(picker).toHaveValue('local:large');
});

test('a standalone generated-app workflow uses its logo to toggle the live Factory canvas', async t => {
  const {page,errors} = await startWorkflowFixture(t,{localCanvas:true,viewport:{width:1280,height:800}});
  const heading = page.getByRole('heading',{name:'Artifact',exact:true});
  const output = page.getByRole('region',{name:'Artifact output stream'});
  const toggle = page.getByRole('button',{name:'View workflow output'});
  await page.waitForFunction(()=>window.channels?.['private-first']);
  const emit = (type,data={}) => page.evaluate(([type,data])=>window.channels['private-first'].onMessage({type,data}),[type,data]);
  await expect(heading).toBeVisible();
  assert.deepEqual(await page.evaluate(()=>window.themeScope),{appId:'orchard',applyToDocument:false});
  await expect.poll(()=>heading.evaluate(el=>getComputedStyle(el).getPropertyValue('--color-primary').trim())).toBe('#346849');
  assert.equal(await page.locator('html').evaluate(el=>getComputedStyle(el).getPropertyValue('--color-primary').trim()),'#bc1763');
  await expect(page).toHaveTitle('Owner portal');
  await expect(toggle.locator('img')).toHaveAttribute('src','/orchard-mark.svg');
  const placeholder = output.getByRole('img',{name:'Orchard Kitchen logo'});
  await expect(placeholder).toHaveAttribute('src','/orchard-mark.svg');
  await expect.poll(()=>placeholder.evaluate(img=>img.complete && img.naturalWidth>0)).toBe(true);
  assert.equal(await page.evaluate(()=>performance.getEntriesByType('resource').some(r => r.name.endsWith('/space.svg'))),false);
  await toggle.click();
  await expect(output).toHaveCount(0);
  await toggle.click();
  await expect(heading).toBeVisible();
  await emit('chat.awaiting_reply');
  await page.getByRole('textbox',{name:'Study message'}).fill('Review the schedule.');
  await page.getByRole('button',{name:'Send message'}).click();
  assert.deepEqual(await page.evaluate(()=>window.sent.map(m=>m.text)),['Review the schedule.']);
  await emit('chat.ui.render',{tool_call_id:'study-1',component_type:'StudyReview',tool_name:'StudyReview',
    display:'artifact',awaiting_response:true,payload:{title:'Friday schedule',artifact_id:'friday-report',
      actions:[{tool:'refresh_schedule',label:'Refresh schedule',params:{view:'team'}}]}});
  await expect(heading).toBeVisible();
  await expect(output.getByRole('heading',{name:'Friday schedule'})).toBeVisible();
  await expect(placeholder).toHaveCount(0);
  const submitted = [];
  await page.route('**/api/tool-call/respond',route=>{
    submitted.push({body:route.request().postDataJSON(),authorization:route.request().headers().authorization});
    return route.fulfill({json:{status:'success'}});
  });
  await output.getByRole('button',{name:'Approve review'}).click();
  await expect.poll(()=>submitted).toEqual([{body:{event_id:'study-1',response_data:{answer:'approve'}},authorization:'Bearer test-scope'}]);
  await output.getByRole('button',{name:'Refresh schedule'}).click();
  const action = await page.evaluate(()=>window.actions[0]);
  assert.ok(action.action_id);
  expect(action).toMatchObject({type:'artifact.action',artifact_id:'friday-report',tool:'refresh_schedule',
    params:{view:'team'},context:{app_id:'orchard',chat_id:'private-first',user_id:'owner',workflow_name:'StudyReview'}});
  await expect(output.getByRole('button',{name:'Working…'})).toBeDisabled();
  await emit('artifact.action.completed',{action_id:action.action_id,artifact_id:action.artifact_id});
  await expect(output.getByRole('button',{name:'Refresh schedule'})).toBeEnabled();
  await emit('chat.awaiting_reply');
  await page.getByRole('textbox',{name:'Study message'}).fill('What changed on Friday?');
  await page.getByRole('button',{name:'Send message'}).click();
  expect(await page.evaluate(()=>window.sent.at(-1))).toMatchObject({text:'What changed on Friday?',
    context:{artifact_context:{artifact_id:'friday-report'}}});
  // Returning to the same component at a smaller size starts with the composer.
  await page.setViewportSize({width:390,height:844});
  await page.reload();
  await page.waitForFunction(()=>window.channels?.['private-first']);
  await expect(page.getByRole('textbox',{name:'Study message'})).toBeVisible();
  await expect(heading).toHaveCount(0);
  await expect(toggle.locator('img')).toHaveAttribute('src','/orchard-mark.svg');
  await toggle.click();
  await expect(placeholder).toBeVisible();
  await page.getByRole('button',{name:'Collapse artifact workspace'}).click();
  await expect(heading).toHaveCount(0);
  await expect(toggle).toBeVisible();
  assert.deepEqual(errors,[]);
});

test('a resumed app canvas restores its saved review from session metadata and preserves live event order', async t => {
  const {page,errors} = await startWorkflowFixture(t,{localCanvas:true,viewport:{width:1280,height:800}});
  const output = page.getByRole('region',{name:'Artifact output stream'});
  const toggle = page.getByRole('button',{name:'View workflow output'});
  const composer = page.getByRole('textbox',{name:'Study message'});
  const scope = {chat_id:'private-first',app_id:'orchard',user_id:'owner',workflow_name:'StudyReview'};
  const saved = {tool_call_id:'saved-call',tool_name:'StudyReview',component_type:'StudyReview',workflow_name:'StudyReview',
    display:'artifact',response_available:true,payload:{title:'Saved team schedule',artifact_id:'schedule-v2',
      interaction_type:'ui_tool',decision:{day:'Tuesday',approved_shifts:[1,3]}}};
  const meta = {chat_exists:true,...scope,last_artifact:saved};
  const sendFrame = f => page.evaluate(frame => window.channels['private-first'].onMessage(frame),f);
  const emit = (type,data) => sendFrame({type,data});
  const connect = () => page.waitForFunction(()=>window.channels?.['private-first']);
  await connect();
  await page.reload();
  await connect();
  await emit('chat.text',{agent:'Scheduler',index:0,replay:true,content:'Review the saved schedule.'});
  await expect(page.getByRole('region',{name:'Study conversation'})).toContainText('Review the saved schedule.');
  await emit('chat.chat_meta',{...meta,app_id:'another-app'});
  await emit('chat_meta',{...meta,user_id:'another-owner'});
  await emit('chat_meta',{...meta,chat_id:'another-chat'});
  await emit('chat_meta',{...meta,last_artifact:{...saved,workflow_name:'AnotherReview'}});
  await emit('chat_meta',{...meta,last_artifact:{...saved,display:'inline'}});
  await emit('chat_meta',{...meta,chat_exists:false});
  await sendFrame({type:'unknown',content:JSON.stringify({type:'chat_meta',data:meta})});
  await expect(output.getByRole('img',{name:'Orchard Kitchen logo'})).toBeVisible();

  await emit('chat.chat_meta',{...meta,last_artifact:{...saved,response_available:false}});
  await expect(output.getByRole('region',{name:'Inactive saved review'})).toBeVisible();
  assert.equal(await output.getByText('Saved team schedule').evaluate(el=>Boolean(el.closest('[inert]'))),true);
  const responses = [];
  await page.route('**/api/tool-call/respond',route=>{
    responses.push({body:route.request().postDataJSON(),token:route.request().headers().authorization});
    return route.fulfill({json:{status:'success'}});
  });
  await sendFrame({type:'chat_meta',...meta,last_artifact:{...saved,display:'fullscreen'}});
  await expect(output.getByRole('heading',{name:'Saved team schedule'})).toBeVisible();
  await output.getByRole('button',{name:'Approve review'}).click();
  await expect.poll(()=>responses).toEqual([{body:{event_id:'saved-call',response_data:saved.payload.decision},token:'Bearer test-scope'}]);
  await composer.fill('Which team did this study cover?');
  await page.getByRole('button',{name:'Send message'}).click();
  expect(await page.evaluate(()=>window.sent.at(-1).context.artifact_context)).toMatchObject({
    id:'saved-call',artifact_id:'schedule-v2',chat_id:'private-first',workflow_name:'StudyReview',type:'StudyReview',display:'fullscreen'});

  const update = (id,title) => emit('ui.update',{...scope,tool_call_id:id,patch:{title}});
  await update('another-call','Unrelated patch');
  await expect(output.getByRole('heading',{name:'Saved team schedule'})).toBeVisible();
  await update('saved-call','Patched schedule');
  await emit('chat_meta',meta);
  await expect(output.getByRole('heading',{name:'Patched schedule'})).toBeVisible();
  await emit('ui.dismiss',{...scope,tool_call_id:'another-call'});
  await expect(output.getByRole('heading',{name:'Patched schedule'})).toBeVisible();
  await emit('ui.dismiss',{...scope,tool_call_id:'saved-call'});
  await expect(output).toHaveCount(0);
  await toggle.click();
  await expect(output.getByRole('img',{name:'Orchard Kitchen logo'})).toBeVisible();
  await emit('chat_meta',meta);
  await expect(output.getByRole('button',{name:'Approve review'})).toHaveCount(0);

  await toggle.click();
  await expect(output).toHaveCount(0);
  const render = (id,display) => emit('ui.render',{...scope,tool_call_id:id,component:'StudyReview',
    display_mode:display,awaiting_response:true,payload:{title:id}});
  await render('New review','artifact');
  await emit('chat_meta',meta);
  await emit('ui.render',{...saved,display_mode:'artifact',replay:true,payload:{title:'Old replay'}});
  await expect(output.getByRole('heading',{name:'New review'})).toBeVisible();
  await expect(composer).toBeVisible();
  for (const alias of ['view','fullscreen']) {
    await render('Focused '+alias,alias);
    await expect(output.getByRole('heading',{name:'Focused '+alias})).toBeVisible();
    await expect(composer).toHaveCount(0);
    await page.getByRole('button',{name:'Return to chat'}).click();
    await expect(composer).toBeVisible();
  }

  await page.setViewportSize({width:390,height:844});
  await page.reload();
  await connect();
  await emit('chat_meta',{...meta,last_artifact:{...saved,display:'view'}});
  await expect(composer).toBeVisible();
  await expect(output).toHaveCount(0);
  await toggle.click();
  await expect(output.getByRole('heading',{name:'Saved team schedule'})).toBeVisible();
  await page.getByRole('button',{name:'Collapse artifact workspace'}).click();
  await render('New mobile review','artifact');
  await expect(output.getByRole('heading',{name:'New mobile review'})).toBeVisible();
  await emit('ui.dismiss',{...scope,tool_call_id:'New mobile review'});
  await expect(composer).toBeVisible();
  assert.deepEqual(errors,[]);
});


for (const viewport of [{width:1440,height:900},{width:390,height:844}]) {
  test(`DesignDocs breakdown follows the active review at ${viewport.width}px`, async t => {
    const {page,errors} = await startWorkflowFixture(t,{localCanvas:true,permissionsReview:true,viewport});
    await page.waitForFunction(()=>window.channels?.['private-first']);
    const submitted = [];
    await page.route('**/api/tool-call/respond',route=>{
      submitted.push(route.request().postDataJSON());
      return route.fulfill({json:{status:'success'}});
    });
    const show = (id) => page.evaluate(id => window.channels['private-first'].onMessage({
      type:'chat.tool_call', tool_call_id:id, tool_name:'save_design_docs_bundle', component_type:'ApprovalCard',
      display:'inline', workflow_name:'DesignDocs', awaiting_response:true,
      payload:{review_id:id,title:'Review permissions '+id,checkpoints:['Internal role id'],
        permissions_breakdown:{features:['Reports'],access:['Login does not assign roles.',id === 'original' ? 'Reader can read reports.' : 'Manager can edit reports.']},
        actions:[
          {id:'approve',label:'Approve permissions',approved:true,payload:{review_id:id}},
          {id:'request_changes',label:'Request changes',approved:false,payload:{review_id:id}},
        ],
      },
    }),id);
    await show('original');
    const original = page.locator('section').filter({has:page.getByRole('heading',{name:'Review permissions original'})});
    const opener = original.getByRole('button',{name:'View breakdown'});
    await opener.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('heading',{name:'Permissions breakdown'})).toBeVisible();
    await expect(page.getByText('Reader can read reports.')).toBeVisible();
    await expect(page.getByText('Login does not assign roles.', {exact:true})).toBeVisible();
    const panel = page.getByRole('region',{name:'Artifact output stream'});
    await show('revised');
    await expect(panel.getByText('Manager can edit reports.')).toBeVisible({timeout:3000});
    await expect(panel.getByText('Reader can read reports.')).toHaveCount(0);
    await expect(panel.getByRole('button',{name:'Approve permissions'})).toHaveCount(0);
    assert.deepEqual(submitted,[]);
    const revised = page.locator('section').filter({has:page.getByRole('heading',{name:'Review permissions revised'})});
    const revisedOpener = revised.getByRole('button',{name:'View breakdown'});
    const collapse = page.getByRole('button',{name:'Collapse artifact workspace'});
    if (viewport.width === 390) await collapse.click();
    await revisedOpener.focus();
    await page.keyboard.press('Enter');
    await expect(panel.getByText('Manager can edit reports.')).toBeVisible();
    await expect(panel.getByText('Reader can read reports.')).toHaveCount(0);
    await expect(panel.getByRole('button',{name:'Approve permissions'})).toHaveCount(0);
    assert.deepEqual(submitted,[]);
    if (viewport.width === 390) {
      await expect(collapse).toBeFocused();
      await collapse.click();
      await expect(revisedOpener).toBeFocused();
    }
    await expect(page.getByText('Superseded by a newer permissions review.')).toBeVisible();
    await expect(page.getByRole('button',{name:'View breakdown',exact:true})).toHaveCount(1);
    await expect(page.getByRole('button',{name:'Approve permissions',exact:true})).toHaveCount(1);
    const approve = revised.getByRole('button',{name:'Approve permissions'});
    await approve.evaluate(button=>{ button.click(); button.click(); });
    await expect.poll(()=>submitted.length).toBe(1);
    await expect(approve).toHaveCount(0);
    assert.equal(submitted[0].event_id,'revised');
    assert.equal(submitted[0].response_data.review_id,'revised');
    assert.deepEqual(errors,[]);
  });
}

for (const width of [390, 1280]) {
  test('embedded approvals keep one scoped waiter through history, replay and reconnect at ' + width, async t => {
    const {page,errors}=await startWorkflowFixture(t,{
      viewport:{width,height:844},advisor:{workflow:'DesignDocs',resume:true,message:'Do not auto-send.'},
    });
    page.setDefaultTimeout(6000);
    const posts=[];
    await page.route('**/api/tool-call/respond', route=>{
      const request=route.request();
      posts.push({body:request.postDataJSON(),authenticated:request.headers().authorization==='Bearer test-scope'});
      return request.postDataJSON().event_id==='lost' ? route.fulfill({status:503,json:{}})
        : route.fulfill({json:{status:'success'}});
    });
    const emit=(...frames)=>page.evaluate(events=>{for(const event of events) window.channels.first.onMessage(event)},frames);
    const tool=(id,extra={})=>({
      tool_call_id:id,tool_name:'save_design_docs_bundle',component_type:'ApprovalCard',display:'inline',
      workflow_name:'DesignDocs',awaiting_response:true,response_available:true,
      payload:{review_id:'review-'+id,title:'Draft '+id,workflow_primitive:'approval_card',actions:[
        {id:'request_changes',label:'Revise '+id,approved:false,payload:{review_id:'review-'+id}},
      ]},...extra,
    });
    const standalone=(id,extra={})=>({type:'chat.tool_call',data:{...tool(id),corr:id,replay:true,...extra}});
    const boundary=(tools,start_index=0,scope={})=>({type:'chat.resume_boundary',data:{
      chat_id:'first',message_count:2,chat_status:'in_progress',ag2_resume:{start_index,events:tools.map(item=>({
        role:'assistant',metadata:{tool_call:{tool_call_status:'pending',tool_call_completed:false,...item}},
      }))},...scope,
    }});
    const action=id=>page.getByRole('button',{name:'Revise '+id,exact:true});
    const composer=page.getByRole('textbox',{name:'Ask Studio'});
    const decision=tool('current');
    const replay=async()=>{
      await page.waitForFunction(()=>window.channels?.first);
      await emit({type:'chat.text',data:{index:1,replay:true,agent:'Designer',content:'Previous answer'}},
        boundary([decision]),boundary([decision]));
      await expect(page.getByText('Previous answer',{exact:true})).toHaveCount(1);
      await expect(action('current')).toHaveCount(1);
      await expect(composer).toBeDisabled();
      assert.deepEqual(posts,[]);
    };
    await replay();
    await page.reload();await replay();
    const rationale=id=>page.locator('section').filter({has:page.getByRole('heading',{name:'Draft '+id,exact:true})})
      .getByPlaceholder('Add context for your decision.');
    await rationale('current').fill('Preserve my edits');
    await emit(boundary([],2),standalone('current'),standalone('current'));
    await expect(rationale('current')).toHaveValue('Preserve my edits');
    await expect(composer).toBeDisabled();
    await emit(boundary([tool('foreign')],0,{user_id:'other'}),boundary([tool('wrongChat')],0,{chat_id:'other'}),
      boundary([tool('otherApp',{app_id:'other'})],1),standalone('otherWorkflow',{workflow_name:'Other'}),
      standalone('wrongSession',{chat_id:'other'}),standalone('badPayload',{payload:{...tool('badPayload').payload,app_id:'other'}}),
      standalone('current',{payload:tool('changed').payload}),
      boundary([tool('old',{tool_call_completed:true,tool_call_status:'completed'})],1),standalone('old'),
      standalone('expired',{response_available:false}),standalone('unset',{response_available:undefined}));
    const inactive = page.getByRole('region',{name:'Inactive saved review'});
    await expect(inactive).toHaveCount(2);
    await expect(inactive.locator('[inert] button')).toHaveCount(2);
    for(const id of ['foreign','wrongChat','otherApp','otherWorkflow','wrongSession','badPayload','changed','old']){
      await expect(page.getByText('Draft '+id,{exact:true})).toHaveCount(0);
    }
    await expect(action('current')).toBeVisible();
    await action('current').evaluate(el=>{el.click();el.click()});
    await expect(action('current')).toHaveCount(0);
    assert.deepEqual(posts,[{authenticated:true,body:{event_id:'current',response_data:{status:'submitted',action:'request_changes',
      review_id:'review-current',approved:false,rationale:'Preserve my edits',workflow_name:'DesignDocs'}}}]);
    await emit(standalone('current'),standalone('fresh'));
    await expect(action('fresh')).toBeVisible();
    await expect(action('current')).toHaveCount(0);
    await emit(standalone('fresh',{payload:tool('wrong').payload,tool_call_completed:true}),
      boundary([tool('fresh',{payload:tool('wrong').payload,tool_call_completed:true})]));
    await expect(action('fresh')).toBeVisible();
    await rationale('fresh').fill('Keep this on reconnect');
    await expect(composer).toBeDisabled();
    await page.evaluate(()=>window.channels.first.onClose({code:1006}));
    await page.waitForFunction(()=>window.sockets.length===2);
    await emit(boundary([],2));
    await expect(page.getByRole('region',{name:'Inactive saved review'}).filter({hasText:'Draft fresh'})).toBeVisible();
    await expect(composer).toBeEnabled();
    await emit(standalone('fresh'));
    await expect(action('fresh')).toBeVisible();
    await expect(composer).toBeDisabled();
    await expect(rationale('fresh')).toHaveValue('Keep this on reconnect');
    await emit(boundary([tool('fresh',{tool_call_completed:true,tool_call_status:'completed'})]));
    await expect(action('fresh')).toHaveCount(0);
    await expect(composer).toBeEnabled();
    const permissions=id=>({...tool(id).payload,checkpoints:['Roles'],permissions_breakdown:{
      features:['Report'],access:['Reader reads approved reports.']},
      actions:[{id:'approve',label:'Review permissions '+id,approved:true,payload:{review_id:'review-'+id}}]});
    await emit(boundary([tool('live',{payload:permissions('live')})]),
      standalone('older',{payload:permissions('older'),response_available:false}));
    await expect(page.getByRole('button',{name:'Review permissions live',exact:true})).toBeVisible();
    await expect(composer).toBeDisabled();
    await emit({type:'chat.ui.dismiss',data:{tool_call_id:'live'}});
    await expect(composer).toBeEnabled();
    await emit(standalone('lost'));
    await action('lost').click();
    await expect(page.getByText(/server did not confirm/).first()).toBeVisible();
    await expect(composer).toBeDisabled();
    await page.evaluate(()=>window.select('second'));
    await page.waitForFunction(()=>window.channels.second && window.closedChats.includes('first'));
    await emit(standalone('late'));
    await page.evaluate(frame=>window.channels.second.onMessage(frame),boundary([],0,{chat_id:'second'}));
    await expect(composer).toBeEnabled();
    await expect(action('late')).toHaveCount(0);
    await expect(action('lost')).toHaveCount(0);
    await page.evaluate(([terminal,stale])=>{
      const send=window.channels.second.onMessage;
      send(terminal);send(stale);
      send({type:'chat.text',data:{agent:'Designer',content:'Final text'}});
    },[boundary([],0,{chat_id:'second',chat_status:'completed'}),standalone('terminal')]);
    await expect(page.getByText('Final text',{exact:true})).toBeVisible();
    await expect(action('terminal')).toHaveCount(0);
    assert.equal(posts.length,2);
    assert.deepEqual(await page.evaluate(()=>[window.starts,window.sent]),[[],[]]);
    assert.deepEqual(errors,[]);
  });
}

test('an approval before history holds the initial Overview question until the waiter is released', async t => {
  const {page,errors}=await startWorkflowFixture(t,{advisor:{workflow:'DesignDocs',message:'Keep this question'}});
  await page.waitForFunction(()=>window.channels?.['private-first']);
  const emit = (...events) => page.evaluate(events=>{
    const send=window.channels['private-first'].onMessage;
    for (const event of events) send(event);
  },events);
  const earlier={type:'chat.tool_call',data:{tool_call_id:'first-review',tool_name:'save_design_docs_bundle',
    component_type:'ApprovalCard',display:'inline',workflow_name:'DesignDocs',replay:true,response_available:true,
    awaiting_response:true,payload:{title:'First review',review_id:'review-a',capture_rationale:false}}};
  await emit({type:'chat.awaiting_reply'},earlier);
  const composer=page.getByRole('textbox',{name:'Ask Studio'});
  await expect(page.getByRole('heading',{name:'First review'})).toBeVisible();
  await expect(composer).toBeDisabled();
  assert.deepEqual(await page.evaluate(()=>window.sent),[]);
  await emit({type:'chat.ui.dismiss',data:{tool_call_id:'first-review'}});
  await expect.poll(()=>page.evaluate(()=>window.sent.map(m=>m.text))).toEqual(['Keep this question']);
  assert.equal(await page.evaluate(()=>window.starts.length),1);
  assert.deepEqual(errors,[]);
});


test('a reconnect boundary before commit cannot consume the later live review refresh', async t => {
  const {page,errors} = await startWorkflowFixture(t,{advisor:{resume:true,verify:true,mentions:true}})
  await page.waitForFunction(() => window.channels.first)
  const composer = page.getByRole('textbox',{name:'Ask Studio'})
  const boundary = () => page.evaluate(() => window.channels.first.onMessage({
    type:'chat.resume_boundary',data:{chat_id:'first',message_count:2,chat_status:'in_progress'},
  }))
  await boundary()
  await expect(composer).toBeEditable()
  const mention = page.getByRole('button', {name:'Mention an agent'})
  await expect(mention).toBeEnabled()
  await composer.fill('Please revise the app')
  await composer.press('Enter')
  await page.waitForFunction(() => window.sent.length === 1)
  await page.evaluate(() => window.channels.first.onClose({code:1006}))
  await page.waitForFunction(() => window.sockets.length === 2)
  await boundary()
  const scope = {chatId:'first',appId:'studio',workflow:'StudioAdvisor'}
  assert.deepEqual(await page.evaluate(() => window.reviewReads),[scope])
  await page.evaluate(() => {
    window.committed = true
    const waiter = {chat_id:'first',workflow:'StudioAdvisor'}
    window.channels.first.onMessage({type:'chat.awaiting_reply',data:{...waiter,replay:true}})
    window.channels.first.onMessage({type:'chat.awaiting_reply',data:{...waiter,chat_id:'other'}})
  })
  assert.deepEqual(await page.evaluate(() => window.reviewReads),[scope])
  await page.evaluate(() => window.channels.first.onMessage({
    type:'chat.awaiting_reply',data:{chat_id:'first',workflow:'StudioAdvisor'},
  }))
  assert.deepEqual(await page.evaluate(() => window.reviewReads),[scope,scope])
  await expect(composer).toBeDisabled()
  await expect(mention).toBeDisabled()
  assert.deepEqual(await page.evaluate(() => window.addressed),[])
  assert.deepEqual(await page.evaluate(() => [window.starts.length, window.sent.length]),[0,1])
  assert.deepEqual(errors,[])
})
