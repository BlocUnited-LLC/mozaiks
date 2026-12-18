import assert from 'node:assert/strict';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { build } from 'esbuild';
import { reactAlias } from './artifactPreviewFixture.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const src = file => JSON.stringify(path.resolve(shell, '../chat-ui/src', file));

async function chatBundle() {
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React from 'react';
      import { createRoot } from 'react-dom/client';
      import { BrowserRouter } from 'react-router-dom';
      import ChatPage from ${src('pages/ChatPage.js')};
      import WorkflowPlanReview from ${src('../../factory_app/workflows/AgentGenerator/ui/WorkflowPlanReview.jsx')};
      import ApprovalCard from ${src('core/ui/ApprovalCard.js')};
      import { ChatUIProvider } from ${src('context/ChatUIContext.jsx')};
      import NavigationProvider from ${src('providers/NavigationProvider.jsx')};
      import { WebSocketApiAdapter } from ${src('adapters/api.js')};
      import catalog from ${src('config/workflowConfig.js')};
      const auth = { getAccessToken: () => 'fixture', getCurrentUser: async () => ({id:'owner'}) };
      window.mozaiksAuth = auth;
      window.refreshCatalog = () => catalog.fetchWorkflowConfigs();
      window.catalogDiscoverySettled = () => !catalog.fetchInProgress;
      const api = new WebSocketApiAdapter({baseUrl:location.origin, wsUrl:'ws://catalog.test', auth});
      createRoot(document.querySelector('main')).render(
        <BrowserRouter><NavigationProvider config={{appId:'sample', chat_startup_mode:'ask', entry_point:'ValueEngine'}}>
          <ChatUIProvider authAdapter={auth} apiAdapter={api} uiConfig={{chat:{defaultAppId:'sample'}}}
            uiToolRenderer={(event, onResponse) => <WorkflowPlanReview payload={event.payload} workflowName={event.workflow_name} onResponse={onResponse}/>}>
            <ChatPage/>
          </ChatUIProvider>
        </NavigationProvider></BrowserRouter>);
    ` },
    bundle: true, write: false, format: 'esm', outdir: 'out', jsx: 'automatic',
    loader: { '.js': 'jsx', '.png': 'dataurl' },
    nodePaths: [path.join(shell, 'node_modules')],
    alias: { ...reactAlias, 'react-router-dom':path.join(shell, 'node_modules/react-router-dom') },
    define: { 'process.env.NODE_ENV':'"test"', 'process.env':'{}', 'import.meta.env':'{}' },
    plugins: [{ name: 'test-workflows', setup(builder) {
      builder.onResolve({filter:/^@mozaiks\/chat-ui$/},()=>({path:'ui-exports',namespace:'ui-exports'}));
      builder.onLoad({filter:/.*/,namespace:'ui-exports'},()=>({resolveDir:shell,contents:'export {default as ApprovalCard} from "../chat-ui/src/core/ui/ApprovalCard.js"; export {default as DiagramViewer} from "../chat-ui/src/core/ui/DiagramViewer.js";'}));
      builder.onResolve({filter:/^virtual:mozaiks-workflow-ui$/}, () => ({path:'registry',namespace:'fixture'}));
      builder.onLoad({filter:/.*/,namespace:'fixture'}, () => ({contents:'export default {}; export const transitionComponents={};'}));
    } }],
  });
  return bundle.outputFiles.find(file => file.path.endsWith('.js')).text;
}

const chat='review-a', workflow='AgentGenerator',review='review-first',call='approval-01';
const artifact = {
  component_type:'WorkflowPlanReview',tool_name:'mermaid_sequence_diagram',agent_name:'ProjectOverviewAgent',
  workflow_name:workflow,tool_call_id:call,display:'artifact',awaiting_response:true,response_available:true,
  payload:{title:'Review the publishing plan',review_id:review,workflow_count:1,checkpoints:['Review selected record']}
};
const delay = ms => new Promise(resolve=>setTimeout(resolve,ms));
const event = (sock,type,data) => sock.send(JSON.stringify({type,data}));
for (const deny of [false,true]) test(deny?'an expired waiter stays inert after Ask':'live decision remains actionable after Ask',async t=>{
  const script=await chatBundle();
  const browser=await chromium.launch({args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND']});
  t.after(async()=>await browser.close());
  const page=await browser.newPage({viewport:{width:1536,height:990},serviceWorkers:'block'});
  const actions=[],switches=[],errors=[],starts=[],submits=[];
  let active=true,meta=0,inAsk=false;
  page.setDefaultTimeout(10000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/*',async r=>{
    const rq=r.request(),url=new URL(rq.url()),path=url.pathname;
    if (url.hostname!=='catalog.test')return r.abort();
    if (rq.isNavigationRequest())return r.fulfill({contentType:'text/html',body:'<!doctype html><main></main>'});
    let json={};
    if(path==='/api/workflows')json={workflows:[{name:workflow,startup_mode:'AgentDriven'},{name:'ValueEngine',startup_mode:'AgentDriven'}]};
    else if(path==='/api/session/state')json={session_state:{current_chat_id:chat,current_workflow_id:workflow}};
    else if(path.includes('/api/chats/exists/')){await delay(75); json={exists:path.endsWith('/'+workflow+'/'+chat)};}
    else if(path.includes('/api/chats/meta/')){
      meta++;
      json={chat_id:chat,workflow_name:workflow,chat_exists:true,status:0,last_artifact:{...artifact,response_available:active}};
    }else if(path==='/api/tool-call/respond'){
      actions.push(rq.postDataJSON());
      json={status:active?'success':'denied'};
    }else if(path.endsWith('/start')&&rq.method()==='POST')starts.push(path);
    return r.fulfill({json});
  });
  await page.routeWebSocket('**/*',sock=>{
    const url=new URL(sock.url());
    if (url.hostname!=='catalog.test'){errors.push('unexpected socket');return sock.close();}
    sock.onMessage(raw=>{
      const f=JSON.parse(raw);
      if(f.type==='chat.enter_general_mode'){inAsk=true;event(sock,'chat.mode_changed',{mode:'general',general_chat_id:'ask1',general_chat_label:'Ask',general_chat_sequence:1});return;}
      if(f.type==='user.input.submit')submits.push(f.type);
      if(f.type!=='chat.switch_workflow')return;
      switches.push([f.chat_id,f.replay_on_switch]);
      event(sock,'chat.context_switched',{from_chat_id:chat,to_chat_id:chat,workflow_name:workflow,app_id:'sample'});
      if(f.replay_on_switch!==false)event(sock,'chat.tool_call',{...artifact,response_available:active});
    });
    event(sock,'chat_meta',{chat_id:chat,workflow_name:workflow,chat_exists:true});
  });
  const approve=page.getByTestId('approval-action-approve').first();
  const inactive=page.getByRole('region',{name:'Inactive saved review'}).first();
  // Hydrate before switching, then deliberately omit last_artifact from socket metadata.
  await page.goto('http://catalog.test/chat/sample/AgentGenerator?chat_id=review-a&mode=workflow&workflow=AgentGenerator');
  await page.addScriptTag({type:'module',content:script});
  await expect.poll(()=>switches.length,{timeout:4500}).toBeGreaterThan(0);
  await expect.poll(()=>meta).toBeGreaterThan(0);
  await expect(approve).toBeVisible();
  await delay(650);
  await expect(inactive).toHaveCount(0);
  await approve.click({trial:true});
  await page.getByTitle('Switch to Ask Mode',{exact:true}).first().click();
  await expect.poll(()=>inAsk).toBe(true);
  active=!deny;
  const beforeReturn=meta; await delay(180);
  await page.locator('button[aria-label="Switch to Workflow"]:visible').first().click();
  await expect.poll(()=>switches.filter(([c,replay])=>c===chat&&replay===false).length).toBe(1);
  await delay(550);
  if (!(await approve.isVisible())) await page.locator('button[aria-label="View workflow output"]:visible').first().click();
  await expect(approve).toBeVisible();
  await delay(230);
  assert.deepEqual(switches, [[chat,true],[chat,false]]);
  if(deny){
    await expect(inactive).toBeVisible({timeout:1200});
    assert.ok(meta>beforeReturn,'must revalidate when authority changed without a new socket event');
    assert.ok(await approve.evaluate(b=>b.closest('[inert]')!==null||b.disabled));
    await approve.click({force:true});
  }else{
    await expect(inactive).toHaveCount(0,{timeout:1200});
    await approve.click({timeout:2000});
    await expect.poll(()=>actions.length,{timeout:2000}).toBe(1);
    assert.equal(actions[0].event_id,call);
    assert.equal(actions[0].response_data.review_id,review);
    assert.equal(actions[0].response_data.action,'approve');
    assert.equal(actions[0].response_data.approved,true);
  }
  await delay(220);
  assert.equal(actions.length,deny?0:1);
  assert.deepEqual(starts,[]);
  assert.deepEqual(submits,[]);
  assert.deepEqual(errors,[]);
});
