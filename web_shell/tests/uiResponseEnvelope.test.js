import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { build, transform } from 'esbuild';
import { chromium, expect } from '@playwright/test';
import { reactAlias } from './artifactPreviewFixture.js';
import { submitToolCallResponse } from '../../chat-ui/src/adapters/uiToolResponse.js';
import { applyChatProgressEvent, emptyChatStatusProgress } from '../../chat-ui/src/pages/chatStatusProgress.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const bundle = await build({
  entryPoints: [path.resolve(shell, '../chat-ui/src/core/dynamicUIHandler.js')],
  bundle: true, write: false, format: 'esm', platform: 'node',
  plugins: [{ name: 'external-boundaries', setup(build) {
    build.onResolve({ filter: /(?:adapters\/api|toolsLogger)$/ }, args => ({ path: args.path, namespace: 'test-boundary' }));
    build.onLoad({ filter: /.*/, namespace: 'test-boundary' }, args => ({ contents: args.path.includes('toolsLogger')
      ? 'export const createToolsLogger = () => new Proxy({}, {get: () => () => {}});'
      : 'export const appApi = {};',
    }));
  } }],
});
const { DynamicUIHandler } = await import('data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));

const chatPage = await fs.readFile(path.resolve(shell, '../chat-ui/src/pages/ChatPage.js'), 'utf8');
await transform(chatPage, { loader: 'jsx' });
const revisionHelpers = chatPage.slice(chatPage.indexOf('  const findRevisionArtifact ='),
  chatPage.indexOf('  const handlePendingHarnessDecisionAction ='));
const incomingStart = chatPage.indexOf('  const handleIncoming = useCallback(');
const incomingEnd = chatPage.indexOf('    handleIncomingRef.current = handleIncoming;', incomingStart);
const incomingCallback = chatPage.slice(incomingStart + '  const handleIncoming = useCallback('.length,
  chatPage.lastIndexOf('}, [', incomingEnd) + 1);

for (const type of ['tool_call', 'ui.render']) {
  test(`${type} preserves server response availability without submitting`, async () => {
    const handler = new DynamicUIHandler();
    let update;
    handler.uiUpdateCallbacks.add(value => { update = value; });
    for (const available of [false, true]) {
      await handler.processUIEvent({
        type, tool_name: 'Review', component: 'Review', component_type: 'Review',
        tool_call_id: 'original-event', display: 'artifact', response_available: available,
        payload: {review_id: 'original-review'},
      }, () => assert.fail('Presentation must not submit a response'));
      assert.equal(update.response_available, available);
      assert.equal(update.tool_call_id, 'original-event');
      assert.equal(update.payload.review_id, 'original-review');
    }
  });
}

test('inactive composer input does not intercept the normal resume message', () => {
  const start = chatPage.indexOf('  const isComposerInputRequestToolCall =');
  const end = chatPage.indexOf('  const findPendingComposerInputRequestToolCall =', start);
  const isPending = vm.runInNewContext(chatPage.slice(start, end) + '\nisComposerInputRequestToolCall;');
  const tool = {tool_call_id:'old-input', display:'composer', payload:{interaction_type:'input_request'}};
  assert.equal(isPending({...tool, response_available:false}), false);
  assert.equal(isPending({...tool, response_available:true}), true);
  assert.equal(isPending(tool), true);
  assert.equal(isPending({...tool, response_available:true}, {tool_call_completed:true}), false);
});

test('previous socket metadata cannot revert a synchronously adopted review successor', () => {
  const start=chatPage.indexOf('          onMessage: (data) => {',chatPage.indexOf('connection = api.createWebSocketConnection('));
  const callback=chatPage.slice(start,chatPage.indexOf('          onError:',start));
  const connection={chatId:'previous-review'};
  const currentChatIdRef={current:'next-review'};
  const seen=[];
  const handler=vm.runInNewContext(`({${callback}})`,{
    connection,wsRef:{current:connection},currentChatIdRef,handleIncomingRef:{current:event=>seen.push(event)},
  });
  handler.onMessage({type:'chat_meta',chat_id:'previous-review'});
  assert.equal(seen.length,0,'The old socket is still wsRef.current until React effect cleanup');
  const nextStep = {type:'chat.context_switched',data:{from_chat_id:'next-review',to_chat_id:'step-3', workflow_name:'Build'}};
  handler.onMessage({...nextStep,data:{...nextStep.data,from_chat_id:'previous-review'}});
  assert.equal(seen.length,0,'An old switch cannot rewind the next chat');
  handler.onMessage(nextStep);
  assert.equal(seen.pop(),nextStep,'A second automatic transition can arrive before socket replacement');
  connection.chatId='next-review';
  handler.onMessage({type:'chat_meta',chat_id:'next-review'});
  assert.equal(seen.length,1);
});

test('chat metadata restores pending transitions from enveloped and flat websocket frames', () => {
  const metadata = {
    chat_id: 'theme-chat', workflow_name: 'ThemeCapture', chat_exists: true, cache_seed: 42,
    session_state: {pending_transition_id: 'coding_journey_selector', pending_harness_decision: null},
    last_artifact: {tool_name: 'ThemePreviewCard'},
  };
  for (const frame of [
    {type:'chat_meta', data:metadata},
    {type:'chat_meta', ...metadata},
  ]) {
    const seen = {};
    const receive = vm.runInNewContext(`(${incomingCallback});`, {
      dispatchSurfaceEvent: null, debugFlag: () => false, initSpinnerShownRef: {current:false},
      observeSessionMeta: value => {seen.metadata = value;},
      currentChatId:'theme-chat', currentWorkflowName:'ThemeCapture', activeWorkflowName:'ThemeCapture',
      urlWorkflowName:'ThemeCapture', resolveKnownWorkflowName: value => value,
      conversationModeRef:{current:'workflow'}, setActiveChatId:()=>{}, setCurrentWorkflowName:()=>{},
      setActiveWorkflowName:()=>{}, rememberWorkflowChatSession:()=>{},
      applySessionStatePendingHarnessDecision: value => {seen.decision = value;},
      applySessionStatePendingTransition: value => {seen.transition = value;},
      setCacheSeed: value => {seen.seed = value;}, setStoredChatCacheSeed:()=>{},
      reviewContinuationRef:{current:null}, setChatExists: value => {seen.exists = value;},
      cacheServerLastArtifact: value => {seen.artifact = value;},
    });
    receive(frame);
    assert.equal(seen.transition?.pending_transition_id, 'coding_journey_selector');
    assert.equal(seen.decision, metadata.session_state);
    assert.equal(seen.seed, 42);
    assert.equal(seen.exists, true);
    assert.equal(seen.artifact, metadata.last_artifact);
  }
});

async function loadServerReviewFixture() {
  const root = path.resolve(shell,'../chat-ui/src');
  const start = chatPage.indexOf('  const cacheServerLastArtifact =');
  const callback = chatPage.slice(start,chatPage.indexOf('  const handleMissingBackendArtifact =',start));
  const liveStart = chatPage.indexOf('const artifactMsg = {',chatPage.indexOf("'artifact_payload_prepared'"));
  const live = chatPage.slice(liveStart,chatPage.indexOf('artifactCacheValidRef.current = true;',liveStart));
  const fixture = await build({stdin:{resolveDir:shell,contents:`
    import {projectSavedArtifact} from ${JSON.stringify(path.join(root,'components/chat/inlineSurfaces.js'))};
    import {isCanvasDisplay} from ${JSON.stringify(path.join(root,'state/uiSurfaceReducer.js'))};
    import {scheduleArtifactRestore} from ${JSON.stringify(path.join(root,'session/artifactRestore.js'))};
    export function restore(snapshot, {prior=[], race, send} = {}) {
      let stored, messages=prior, writes=0;
      const currentChatId='chat-a', currentWorkflowName='Review';
      const currentChatIdRef={current:currentChatId}, currentArtifactMessagesRef={current:prior};
      const currentAppId='sample', currentUserId='owner', api={}, getAccessToken=()=>null;
      const calls=[], submitToolCallResponse=send || ((id,answer)=>calls.push({id,answer}));
      const useCallback=value=>value;
      const getStoredArtifactPanelOpen=()=>false,readStoredCurrentArtifact=()=>null,readStoredLastArtifact=()=>null;
      const writeStoredLastArtifact=(chat,record)=>{ stored={chat,record};writes++; };
      const writeStoredCurrentArtifact=()=>{};
      const setCurrentArtifactMessages=update=>{
        messages=typeof update==='function'?update(messages):update;
        currentArtifactMessagesRef.current=messages;
      };
      const artifactRevisionRef={current:0},reviewContinuationRef={current:null},artifactCacheValidRef={},lastArtifactEventRef={},
        artifactAutoClearRef={},artifactRestoredOnceRef={};
      const setLayoutMode=()=>{},setIsSidePanelOpen=()=>{};
      ${callback}
      if (race) {
        let flush;
        scheduleArtifactRestore(artifactRevisionRef,()=>{messages=[];},fn=>{flush=fn;});
        const {tool_call_id:toolCallId,tool_name:toolName,component_type:componentType,payload:artifactPayload}=snapshot;
        const displayMode='artifact',workflow_name='Review',resolvedAgentName='AgentGenerator';
        const onResponse=()=>true,update={response_available:true};
        ${live}
        if (race==='denial') cacheServerLastArtifact({...snapshot,response_available:false});
        flush();
        return messages[0]?.toolCall;
      }
      const refresh=record=>cacheServerLastArtifact(record,{workflowName:currentWorkflowName});
      const restored=refresh(snapshot);
      return {restored,messages,stored,writes,calls,currentChatIdRef,refresh};
    }
  `},bundle:true,write:false,format:'esm',platform:'node'});
  const {restore} = await import('data:text/javascript;base64,'+Buffer.from(fixture.outputFiles[0].text).toString('base64'));
  return restore;
}

const restore = await loadServerReviewFixture();

test('ChatPage only binds a decision to the active server review in this chat', () => {
  const saved = {tool_name:'show_review',component_type:'DecisionSheet',tool_call_id:'decision-1',response_available:true,
    payload:{artifact_id:'sheet-original',interaction_type:'ui_tool',choices:['Retry','Continue']}};
  for (const display of ['artifact','view','fullscreen']) {
    const result = restore({...saved,display});
    assert.equal(result.restored,true);
    assert.equal(result.stored.chat,'chat-a');
    assert.deepEqual(result.stored.record.payload,saved.payload);
    const {onResponse,...tool} = result.messages[0].toolCall;
    assert.deepEqual(tool,{...saved,display,workflow_name:'Review',restored:true});
    assert.deepEqual(result.calls,[]);
    onResponse({action:'confirm'});
    assert.deepEqual(result.calls,[{id:'decision-1',answer:{action:'confirm'}}]);
    result.currentChatIdRef.current = 'other-chat';
    assert.throws(() => onResponse({action:'confirm'}), /not active/);
    result.currentChatIdRef.current = 'chat-a';
    result.refresh({...saved,display,response_available:false});
    assert.throws(() => onResponse({action:'confirm'}), /not active/);
    result.refresh({...saved,display,tool_call_id:'replacement'});
    assert.throws(() => onResponse({action:'confirm'}), /not active/);
    assert.equal(result.calls.length,1);
  }
  for (const patch of [{chat_id:'another'}, {app_id:'another'}, {user_id:'another'}]) {
    assert.equal(restore({...saved,...patch}).writes,0);
  }
  for (const patch of [{response_available:false},{response_available:undefined},{tool_call_id:null},{workflow_name:'Prior'}]) {
    const inactive = restore({...saved,...patch}).messages[0].toolCall;
    assert.equal(inactive.response_available,false);
    assert.equal(inactive.onResponse,null);
  }
  const live = {toolCall:{...saved,tool_call_id:'newer',payload:{title:'Latest live edit'}}};
  const late = restore(saved,{prior:[live]});
  assert.deepEqual(late.messages,[live]);
  assert.equal(late.writes,0);
  const revoked = restore({...saved,tool_call_id:'newer',response_available:false},{prior:[live]});
  assert.equal(revoked.messages[0].toolCall.response_available,false);
  assert.deepEqual(revoked.messages[0].toolCall.payload,live.toolCall.payload);
  const plan = {...saved,display:'artifact',component_type:'WorkflowPlanReview'};
  const liveCall = restore(plan,{race:'approval'});
  assert.equal(liveCall.response_available,true);
  assert.equal(liveCall.onResponse(),true);
  assert.equal(restore(plan,{race:'denial'}).response_available,false);
  const inline = restore({...saved,display:'inline'});
  assert.equal(inline.restored,false);
  assert.equal(inline.writes,0);
  assert.deepEqual(inline.messages,[]);
});

test('ChatPage approvals preserve original request identity through real browser controls and trigger HTTP', async t => {
  const root = path.dirname(shell);
  const normalizerStart = chatPage.indexOf('  const buildPendingHarnessDecision =');
  const normalizer = chatPage.slice(normalizerStart, chatPage.indexOf('  const applySessionStatePendingHarnessDecision =', normalizerStart));
  const approvalStart = chatPage.indexOf('  const handlePendingHarnessDecisionAction =');
  const approval = chatPage.slice(approvalStart, chatPage.indexOf('  useEffect(', approvalStart));
  const decision = (round = 1) => ({
    decision_id:`decision-${round}`, decision_type:'workflow_reentry',
    message:'This change needs a reviewed workflow.', rationale:'The request changes the saved design.',
    recommended_workflow_id:'ThemeCapture', requires_confirmation:true,
    actions:[{action_id:'run_recommended_workflow', action_type:'run_workflow',
      workflow_id:'ThemeCapture', label:`Approve design ${round}`}],
  });
  const refinement = {raw_user_request:'Update the accent.', artifact_kind:'app_bundle', artifact_key:'app_bundle',
    artifact_version_id:'baseline', source_surface:'app_review'};
  const fixture = await build({
    stdin:{resolveDir:shell, loader:'jsx', contents:`
      import React, {useState,useCallback,useEffect,useRef} from 'react';
      import {createRoot} from 'react-dom/client';
      import {MemoryRouter,useLocation,useNavigate} from 'react-router-dom';
      import {useWorkflowStart} from ${JSON.stringify(path.join(root,'chat-ui/src/hooks/useWorkflowStart.js'))};
      import {useChatStartupEffects} from ${JSON.stringify(path.join(root,'chat-ui/src/hooks/useChatStartupEffects.js'))};
      import {useConversationModeController} from ${JSON.stringify(path.join(root,'chat-ui/src/hooks/useConversationModeController.js'))};
      import {applyChatProgressEvent,emptyChatStatusProgress} from ${JSON.stringify(path.join(root,'chat-ui/src/pages/chatStatusProgress.js'))};
      import HarnessDecisionCard from ${JSON.stringify(path.join(root,'factory_app/app/ui/components/HarnessDecisionCard.jsx'))};
      const authFetch=(...args)=>fetch(...args);
      function Fixture(){
        const location=useLocation(),navigate=useNavigate();
        const queryChatId=new URLSearchParams(location.search).get('chat_id');
        const [pendingHarnessDecision,setPendingHarnessDecision]=useState(null);
        const [pendingHarnessDecisionError,setPendingHarnessDecisionError]=useState(null);
        const currentAppId='studio-host', currentUserId='owner', currentWorkflowName='AppReview';
        const auth={};
        const [currentChatId,changeChat]=useState('review-chat');
        const [connectionStatus,setConnectionStatus]=useState('connected');
        const [,setChatStatusProgress]=useState(emptyChatStatusProgress);
        const [messages,setMessagesWithLogging]=useState([{id:'original-request',sender:'user',content:'Update the accent.'}]);
        const messagesRef=useRef(messages);messagesRef.current=messages;
        const currentChatIdRef=useRef(currentChatId),reviewContinuationRef=useRef(null);
        const queryResumeHandledRef=useRef('review-chat:AppReview'),conversationBootstrapRef=useRef(true);
        const workflowMessagesCacheRef=useRef(messages),workflowMessagesSharedRef=useRef(messages);
        const workflowReplayPendingRef=useRef(false),generalMessagesCacheRef=useRef([]);
        const currentWorkflowNameRef=useRef('AppReview');
        useEffect(()=>{
          // The socket owner connects only after the selected chat's route resolves.
          if(currentChatId!==queryChatId) return;
          window.fixtureConnections ||= [];window.fixtureConnections.push(currentChatId);
          setConnectionStatus('connected');
        },[currentChatId,queryChatId]);
        const revisionHandoffRef=useRef(null),pendingTransitionIdRef=useRef(null);
        const refinementModelRef=useRef('gemini');
        const submittedRefinementModelRef=useRef({chatId:'review-chat', model:'openai'});
        const currentArtifactMessagesRef=useRef([{toolCall:{tool_call_id:'original-tool-call',
          payload:{build_registry_id:'owned-build',artifact_kind:'app_bundle',artifact_version_id:'baseline',target_app_id:'target-app'}}}]);
        const setCurrentChatId=id=>{currentChatIdRef.current=id;changeChat(id);};
        const setActiveChatId=()=>{},setCurrentWorkflowName=()=>{},setActiveWorkflowName=()=>{},rememberWorkflowChatSession=()=>{};
        const setConversationMode=()=>{},setWorkflowCompleted=()=>{},setCompletionData=()=>{},setPendingTransitionId=()=>{},setPendingTransitionContext=()=>{};
        const setLoading=()=>{},setPendingWorkflowReply=()=>{};
        const conversationMode='workflow';
        const conversationModeRef=useRef(conversationMode);
        const workflowConfig={resolveKnownWorkflowName:value=>value,getDefaultWorkflow:()=> 'AppReview'};
        const {resumeWorkflowSession}=useConversationModeController({
          currentChatId,setCurrentChatId,currentWorkflowName,currentWorkflowNameRef,
          setCurrentWorkflowName,setActiveChatId,setActiveWorkflowName,rememberWorkflowChatSession,
          conversationMode,setConversationMode,setMessagesWithLogging,messagesRef,
          workflowMessagesCacheRef,workflowMessagesSharedRef,workflowReplayPendingRef,generalMessagesCacheRef,
          sanitizeVisibleWorkflowMessages:value=>value||[],
          sendWsMessage:event=>{window.fixtureSwitches ||= [];window.fixtureSwitches.push(event);return true;},
        });
        useChatStartupEffects({currentAppId,currentUserId,currentChatId,activeChatId:currentChatId,
          queryChatId,queryMode:'workflow',urlWorkflowName:currentWorkflowName,
          currentWorkflowName,conversationMode,connectionStatus,isPrimaryChatRoute:true,
          conversationBootstrapRef,queryResumeHandledRef,workflowConfig,resumeWorkflowSession,
          currentArtifactMessages:currentArtifactMessagesRef.current,layoutMode:'split',
          setActiveChatId,rememberWorkflowChatSession,
        });
        const appId=currentAppId,user={id:currentUserId},config={};
        const dispatchSurfaceEvent=()=>{},debugFlag=()=>false,initSpinnerShownRef=useRef(false);
        const dynamicUIHandler={processUIEvent:async event=>{window.fixtureUpdates ||= [];window.fixtureUpdates.push(event);}};
        const {startWorkflow:startPendingHarnessWorkflow,starting:pendingHarnessDecisionBusy,
          error:pendingHarnessWorkflowStartError}=useWorkflowStart();
        ${normalizer}
        ${revisionHelpers}
        ${approval}
        useEffect(()=>{
          if(window.savedDecision) setPendingHarnessDecision(buildPendingHarnessDecision(window.savedDecision));
        },[]);
        const receive=${incomingCallback};
        const beginRevision=()=>receive({type:'chat.revision_requested',data:{refinement_request:'Update the accent.',artifact_kind:'app_bundle',artifact_key:'app_bundle',
            artifact_version_id:'baseline',source_surface:'app_review',extra:{build_registry_id:'owned-build'}}});
        return <><button onClick={beginRevision}>Request revision</button><output aria-label="Review session">{currentChatId}</output>
          <output aria-label="Review transcript">{messages.map(message=>message.content).join(' ')}</output>
          <output aria-label="Route session">{queryChatId}</output>
          <button onClick={()=>{navigate('/chat?workflow=AppReview&chat_id=unrelated-review&mode=workflow');setCurrentChatId('unrelated-review');}}>Open another conversation</button>
          <HarnessDecisionCard decision={pendingHarnessDecision} busy={pendingHarnessDecisionBusy}
            error={pendingHarnessDecisionError} onAction={handlePendingHarnessDecisionAction}/></>;
      }
      createRoot(document.getElementById('root')).render(<MemoryRouter initialEntries={['/chat?workflow=AppReview&chat_id=review-chat&mode=workflow']}><Fixture/></MemoryRouter>);
    `},
    bundle:true, write:false, jsx:'automatic', loader:{'.js':'jsx'},
    nodePaths:[path.join(shell,'node_modules')],
    alias:{react:path.join(shell,'node_modules/react'),'react-dom':path.join(shell,'node_modules/react-dom')},
    plugins:[{name:'trigger-boundaries',setup(builder){
      builder.onResolve({filter:/ChatUIContext$|adapters\/api$|utils\/resolveWorkflow$/},args=>({path:args.path,namespace:'fixture'}));
      builder.onLoad({filter:/.*/,namespace:'fixture'},args=>({loader:'js',resolveDir:shell,
        contents:args.path.includes('resolveWorkflow') ? "export default ()=> 'AppReview';" : args.path.includes('ChatUIContext')
          ? "export const useChatUI=()=>({auth:{},config:{appId:'studio-host'},user:{id:'owner'}});"
          : 'export const authFetch=(...args)=>fetch(...args);'}));
    }}],
  });
  let savedDecision = null;
  let inlineMode = null;
  const requests=[];
  const server=http.createServer(async(req,res)=>{
    if(req.url==='/fixture.js'){res.setHeader('Content-Type','text/javascript');res.end(fixture.outputFiles[0].text);return;}
    if(req.url==='/'){res.setHeader('Content-Type','text/html');res.end(`<div id="root"></div><script>window.savedDecision=${JSON.stringify(savedDecision)}</script><script src="/fixture.js"></script>`);return;}
    if(req.url.includes('/bundle?')) {
      requests.push({url:req.url,method:req.method});
      res.setHeader('Content-Type','application/json');
      res.end(JSON.stringify({artifact_version_id:'baseline',app_id:'target-app',build_family:'app_bundle',
        workbench:{artifact_version_id:'baseline',target_app_id:'target-app',build_registry_id:'owned-build'},
        workbench_ui:{component:'AppReviewWorkspace',workflow_name:'AppReview'}}));
      return;
    }
    const chunks=[];for await(const chunk of req) chunks.push(chunk);
    requests.push({url:req.url,body:JSON.parse(Buffer.concat(chunks).toString())});
    const round=requests.length+1;
    res.setHeader('Content-Type','application/json');
    if(inlineMode && requests.length===2) {
      res.end(JSON.stringify({execution_mode:inlineMode,
        [inlineMode==='coding_worker'?'coding_worker':'surface_result']:{status:inlineMode==='coding_worker'?'validated':'success',metadata:{build_record_id:'saved-candidate'}},
        review_continuation:{chat_id:'next-review',workflow_id:'AppReview',source_chat_id:'review-chat',
          app_id:'studio-host',target_app_id:'target-app',build_registry_id:'owned-build',artifact_kind:'app_bundle',artifact_version_id:'saved-candidate'}}));
      return;
    }
    res.end(JSON.stringify({execution_mode:'harness_decision', build_registry_id:'owned-build',
      requested_workflow_id:null, workflow_id:'ThemeCapture', change_request_id:`change-${round}`,
      revision_id:`revision-${round}`, harness_decision:{...decision(round),
        trigger_payload:{refinement_request:requests.at(-1).body.trigger_payload.refinement_request}}}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const browser=await chromium.launch({headless:true});t.after(()=>browser.close());
  for(const original of [null,'AppGenerator']){
    await t.test(`restored approval retains original workflow ${original}`,async()=>{
      savedDecision={...decision(),requested_workflow_id:original,change_request_id:'change-1',revision_id:'revision-1',
        metadata:{build_registry_id:'owned-build',source_chat_id:'review-chat'},trigger_source:'refinement',
        trigger_payload:{refinement_request:refinement},context_variables:{}};
      requests.length=0;
      const page=await browser.newPage();
      try{
        await page.goto(`http://127.0.0.1:${server.address().port}`);
        await page.getByRole('button',{name:'Approve design 1',exact:true}).click();
        await expect.poll(()=>requests.length).toBe(1);
        const {url,body}=requests[0];
        assert.equal(url,'/api/workflows/trigger');
        assert.equal(body.build_registry_id,'owned-build');
        assert.equal(body.source_chat_id,'review-chat');
        assert.equal(body.workflow_id??null,original);
        assert.equal(body.trigger_payload.change_request_id,'change-1');
        assert.equal(body.trigger_payload.revision_id,'revision-1');
        assert.deepEqual(body.trigger_payload.refinement_request,refinement);
        assert.equal(Object.hasOwn(body.trigger_payload,'coding_request'),false);
      }finally{await page.close();}
    });
  }
  await t.test('revision event captures registry and fresh decision IDs; repeated approval keeps original null workflow',async()=>{
    savedDecision=null;requests.length=0;
    const page=await browser.newPage();
    try{
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.getByRole('button',{name:'Request revision',exact:true}).click();
      await page.getByRole('button',{name:'Approve design 2',exact:true}).click();
      await expect.poll(()=>requests.length).toBe(2);
      const first=requests[0].body, approved=requests[1].body;
      assert.deepEqual(first.trigger_payload.coding_request,{});
      assert.equal(first.trigger_payload.refinement_request.refinement_model,'openai');
      assert.equal(Object.hasOwn(approved.trigger_payload,'coding_request'),false,'Canonical decision payload replaces the initial opt-in');
      assert.equal(approved.build_registry_id,first.build_registry_id);
      assert.equal(approved.source_chat_id,first.source_chat_id);
      assert.equal(approved.workflow_id??null,first.workflow_id??null);
      assert.equal(approved.trigger_payload.change_request_id,'change-2');
      assert.equal(approved.trigger_payload.revision_id,'revision-2');
      assert.deepEqual(approved.trigger_payload.refinement_request,first.trigger_payload.refinement_request);
      await page.getByRole('button',{name:'Approve design 3',exact:true}).click();
      await expect.poll(()=>requests.length).toBe(3);
      assert.equal(requests[2].body.workflow_id??null,null);
      assert.equal(requests[2].body.trigger_payload.change_request_id,'change-3');
      assert.equal(requests[2].body.trigger_payload.revision_id,'revision-3');
      assert.equal(Object.hasOwn(requests[2].body.trigger_payload,'coding_request'),false);
    }finally{await page.close();}
  });
  for (const mode of ['coding_worker','surface_regeneration']) {
    await t.test(`approved ${mode} adopts its saved result and server-created successor`,async()=>{
      savedDecision=null;requests.length=0;inlineMode=mode;
      const page=await browser.newPage();
      try {
        await page.goto(`http://127.0.0.1:${server.address().port}`);
        await page.getByRole('button',{name:'Request revision',exact:true}).click();
        await page.getByRole('button',{name:'Approve design 2',exact:true}).click();
        await expect(page.getByLabel('Review session')).toHaveText('next-review');
        await expect(page.getByLabel('Route session')).toHaveText('next-review');
        assert.equal(requests.length,3,'One initial trigger, one approval, one saved-bundle GET; no extra workflow launch');
        assert.equal(requests[1].body.source_chat_id,'review-chat');
        assert.equal(requests[1].body.trigger_payload.change_request_id,'change-2');
        assert.equal(requests[1].body.trigger_payload.revision_id,'revision-2');
        const updates=await page.evaluate(()=>window.fixtureUpdates);
        assert.ok(updates.every(update=>update.type==='ui.update' && update.tool_call_id==='original-tool-call'));
        assert.equal(updates.find(update=>update.patch.refinement_result)?.patch.refinement_result.execution_mode,mode);
        await expect(page.getByLabel('Review transcript')).toHaveText('Update the accent.');
        assert.deepEqual(await page.evaluate(()=>window.fixtureSwitches||[]),[],
          'Adoption must preserve the transcript instead of starting a destructive route resume');
        assert.deepEqual(await page.evaluate(()=>window.fixtureConnections),['review-chat','next-review'],
          'The successor still reaches the normal connection path after its route resolves');
        await page.getByRole('button',{name:'Open another conversation',exact:true}).click();
        await expect(page.getByLabel('Review session')).toHaveText('unrelated-review');
        await expect(page.getByLabel('Review transcript')).toHaveText('');
        assert.deepEqual(await page.evaluate(()=>window.fixtureSwitches),[
          {type:'chat.switch_workflow',chat_id:'unrelated-review',replay_on_switch:true},
        ],'Unrelated navigation still requests the selected conversation history');
      } finally {inlineMode=null;await page.close();}
    });
  }
  await t.test('restored approval for another review chat sends no request',async()=>{
    savedDecision={...decision(),metadata:{build_registry_id:'owned-build',source_chat_id:'old-review'},
      trigger_payload:{refinement_request:refinement}};
    requests.length=0;
    const page=await browser.newPage();
    try {
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.getByRole('button',{name:'Approve design 1',exact:true}).click();
      await expect(page.getByText('This decision no longer belongs to the active review. Reopen the app review.')).toBeVisible();
      assert.equal(requests.length,0);
    } finally {await page.close();}
  });
});

async function routeRevisionResult(triggerData, {
  triggerStatus = 200, bundleStatus = 200,
  workbenchUI = { component: 'ReviewWorkspace', workflow_name: 'ExampleBuilder' },
  artifactMessages = [], bundlePatch = {}, abandonChat = false,
  onTriggerPending = null, initialTransition = null,
} = {}) {
  const requests = [];
  const updates = [];
  const messages = [];
  const state = {ChatStatusProgress: emptyChatStatusProgress()};
  const currentChatIdRef = { current: 'review-chat' };
  const reviewContinuationRef = { current: null };
  const queryResumeHandledRef = { current: 'review-chat:AppReview' };
  const revisionHandoffRef = { current: null };
  const pendingTransitionIdRef = { current: initialTransition };
  const handler = new DynamicUIHandler();
  handler.uiUpdateCallbacks.add(update => updates.push(update));
  const setters = Object.fromEntries([
    'CurrentChatId', 'ActiveChatId', 'CurrentWorkflowName', 'ActiveWorkflowName', 'ConversationMode',
    'WorkflowCompleted', 'PendingHarnessDecision', 'PendingHarnessDecisionError', 'Loading', 'PendingWorkflowReply',
    'CompletionData', 'PendingTransitionId', 'PendingTransitionContext', 'ConnectionStatus',
  ].map(name => [`set${name}`, value => {
    state[name] = value;
    if (name === 'CurrentChatId') currentChatIdRef.current = value;
    if (name === 'PendingTransitionId') pendingTransitionIdRef.current = value;
  }]));
  const receive = vm.runInNewContext(`${revisionHelpers}\n(${incomingCallback});`, {
    useCallback:fn=>fn,
    dispatchSurfaceEvent:()=>{},debugFlag:()=>false,initSpinnerShownRef:{current:false},
    appId: 'studio-host', user: {id: 'owner'}, config: {}, auth: {fixture: true}, currentChatId: 'review-chat',
    currentChatIdRef, reviewContinuationRef, queryResumeHandledRef, currentArtifactMessagesRef: { current: artifactMessages },
    revisionHandoffRef, pendingTransitionIdRef,
    refinementModelRef:{current:''}, submittedRefinementModelRef:{current:null},
    currentWorkflowName:'AppReview',currentWorkflowNameRef:{current:'AppReview'},workflowConfig:null,
    conversationModeRef:{current:'workflow'},applyChatProgressEvent,
    setChatStatusProgress:update=>{state.ChatStatusProgress=typeof update==='function'?update(state.ChatStatusProgress):update;},
    isFailedWorkflowSession:status=>status===2,
    dynamicUIHandler: handler, console: {error() {}}, ...setters,
    URLSearchParams, location:{pathname:'/chat',search:'?workflow=AppReview&chat_id=review-chat&mode=workflow&app_id=studio-host'},
    navigate:(url,options)=>{state.navigation={url,options};},
    rememberWorkflowChatSession: (chatId, workflow) => {state.remembered = [chatId, workflow];},
    buildPendingHarnessDecision: decision => decision,
    setMessagesWithLogging: update => {messages.splice(0, messages.length, ...update(messages));},
    authFetch: async (url, options, authOptions) => {
      requests.push({url, options, authOptions});
      if (url === '/api/workflows/trigger') await onTriggerPending?.({receive,state,revisionHandoffRef,currentChatIdRef});
      if (abandonChat) currentChatIdRef.current = 'different-chat';
      return url === '/api/workflows/trigger'
        ? Response.json(triggerData, {status: triggerStatus})
        : Response.json({workbench_ui: workbenchUI, artifact_version_id: 'baseline',
          app_id: 'target-app', build_family: 'app_bundle',
          workbench: {artifact_version_id: 'baseline', target_app_id: 'target-app',
            build_registry_id: 'owned-build', generated_files: {'page.json': 'before'}},
          ...bundlePatch}, {status: bundleStatus});
    },
  });
  await receive({type:'chat.revision_requested',data:{refinement_request:'Update the title',
    artifact_kind:'app_bundle',artifact_key:'app_bundle',artifact_version_id:'baseline',
    source_surface:'app_review',extra:{build_registry_id:'owned-build'}}});
  return {requests, updates, messages, state, revisionHandoffRef, queryResumeHandledRef, receive};
}

const reviewArtifact = {
  id: 'original-artifact-message',
  toolCall: { tool_call_id: 'original-tool-call', component_type: 'AppReviewWorkspace',
    payload: { build_registry_id: 'owned-build', artifact_kind: 'app_bundle',
      artifact_version_id: 'baseline', target_app_id: 'target-app' } },
};

test('wire revision asks the canonical harness to propose scope without supplying paths', async () => {
  const {requests}=await routeRevisionResult({execution_mode:'harness_decision'});
  const payload=JSON.parse(requests[0].options.body).trigger_payload;
  assert.deepEqual(payload.coding_request,{});
  assert.equal(payload.refinement_request.artifact_version_id,'baseline');
});

test('ChatPage incoming events scope progress and clear it while awaiting a reply', async () => {
  const {receive,state}=await routeRevisionResult({execution_mode:'harness_decision'});
  const event={type:'chat.tool_progress',data:{chat_id:'review-chat',workflow_name:'AppReview',
    stage_id:'reviewing',stage_label:'Reviewing changes',completed:1,total:3,sequence:1}};
  await receive(event);
  assert.equal(state.ChatStatusProgress.progress.label,'Reviewing changes');
  await receive({...event,data:{...event.data,chat_id:'different-chat',sequence:2,completed:2}});
  assert.equal(state.ChatStatusProgress.progress.completed,1);
  await receive({type:'chat.awaiting_reply',data:{chat_id:'review-chat',sequence:3}});
  await receive({...event,data:{...event.data,sequence:4,completed:3}});
  assert.equal(state.ChatStatusProgress.progress,null);
  assert.equal(state.ChatStatusProgress.blocked,true);
});

test('wire revision suppresses only its source completion during the handoff', async () => {
  const { requests, revisionHandoffRef } = await routeRevisionResult({execution_mode:'harness_decision'}, {
    initialTransition:'workflow_complete',
    onTriggerPending: ({receive,state,revisionHandoffRef,currentChatIdRef}) => {
      assert.equal(revisionHandoffRef.current.chatId,'review-chat');
      assert.equal(state.PendingTransitionId,null,'A completion that arrived first must be dismissed');
      receive({type:'chat.run_complete',data:{chat_id:'review-chat',status:1}});
      assert.equal(state.PendingTransitionId,null,'The source completion must not block the pending edit');
      currentChatIdRef.current='unrelated-chat';
      receive({type:'chat.run_complete',data:{chat_id:'unrelated-chat',status:1}});
      assert.equal(state.PendingTransitionId,'workflow_complete','An unrelated active chat still completes normally');
    },
  });
  assert.equal(requests.length,1);
  assert.equal(revisionHandoffRef.current.chatId,'review-chat');
});

test('a rejected revision remains visible when its source run completes after the HTTP response', async () => {
  const {receive,state,messages}=await routeRevisionResult({detail:'The selected draft was not found.'}, {triggerStatus:404});
  receive({type:'chat.run_complete',data:{chat_id:'review-chat',status:1}});
  assert.notEqual(state.PendingTransitionId,'workflow_complete');
  assert.equal(messages[0].content,'The selected draft was not found.');
});

test('a pending approval is not covered by a late source completion', async () => {
  const decision={decision_id:'decision',actions:[]};
  const {receive,state}=await routeRevisionResult({execution_mode:'harness_decision',harness_decision:decision});
  receive({type:'chat.run_complete',data:{chat_id:'review-chat',status:1}});
  assert.notEqual(state.PendingTransitionId,'workflow_complete');
  assert.deepEqual(state.PendingHarnessDecision,decision);
});

test('structured backend error detail uses the safe revision fallback', async () => {
  const {messages}=await routeRevisionResult({detail:[{input:'not a user-facing message'}]}, {triggerStatus:422});
  assert.match(messages[0].content,/could not be started/);
  assert.doesNotMatch(messages[0].content,/not a user-facing message|object Object/);
});

test('navigating away clears the revision handoff synchronously', () => {
  const start=chatPage.indexOf('  const setCurrentChatId = useCallback(');
  const end=chatPage.indexOf('  const LOCAL_STORAGE_KEY',start);
  const revisionHandoffRef={current:{chatId:'review-chat'}};
  const savedAskRef={current:{carrier:'review-chat',id:'saved-ask'}};
  const currentChatIdRef={current:'review-chat'};
  const change=vm.runInNewContext(`${chatPage.slice(start,end)}\nsetCurrentChatId;`,{
    useCallback:fn=>fn,revisionHandoffRef,savedAskRef,currentChatIdRef,reviewContinuationRef:{current:null},_setCurrentChatId(){},
  });
  change('review-chat');
  assert.ok(revisionHandoffRef.current);
  assert.equal(savedAskRef.current.id,'saved-ask');
  change('other-chat');
  assert.equal(revisionHandoffRef.current,null);
  assert.equal(savedAskRef.current,null);
});

test('chat refinement patches the existing app artifact without remounting its preview', async () => {
  const response = {execution_mode: 'coding_worker', coding_worker: {
    status: 'validated', metadata: {build_record_id: 'saved-candidate'},
  }};
  const {updates, messages} = await routeRevisionResult(response, {artifactMessages: [reviewArtifact]});
  assert.equal(updates.length, 3);
  assert.ok(updates.every(update => update.type === 'ui.update' && update.tool_call_id === 'original-tool-call'));
  assert.equal(updates[0].patch.refinement_pending, true);
  assert.deepEqual(updates[1].patch.refinement_result, response);
  assert.equal(updates[2].patch.refinement_pending, false);
  assert.deepEqual(messages, []);
});

test('chat refinement never patches a different app artifact', async () => {
  const artifact = structuredClone(reviewArtifact);
  artifact.toolCall.payload.build_registry_id = 'different-build';
  const {updates} = await routeRevisionResult({execution_mode: 'coding_worker', coding_worker: {status: 'planned'}},
    {artifactMessages: [artifact]});
  assert.equal(updates.length, 1);
  assert.equal(updates[0].type, 'ui.render');
  assert.notEqual(updates[0].tool_call_id, artifact.toolCall.tool_call_id);
});

const reviewContinuation = {
  chat_id: 'next-review', workflow_id: 'AppReview', source_chat_id: 'review-chat',
  app_id: 'studio-host', target_app_id: 'target-app', build_registry_id: 'owned-build',
  artifact_kind: 'app_bundle', artifact_version_id: 'saved-candidate',
};

test('chat refinement adopts only the server-created review successor without launching a second run', async () => {
  const {requests, updates, state, messages} = await routeRevisionResult({
    execution_mode: 'coding_worker', coding_worker: {status: 'validated', metadata: {build_record_id: 'saved-candidate'}},
    review_continuation: reviewContinuation,
  }, {artifactMessages: [reviewArtifact]});
  assert.equal(requests.length, 2);
  assert.equal(requests.filter(request => request.options?.method === 'POST').length, 1);
  assert.equal(state.CurrentChatId, 'next-review');
  assert.equal(state.CurrentWorkflowName, 'AppReview');
  assert.equal(state.navigation.url, '/chat?workflow=AppReview&chat_id=next-review&mode=workflow&app_id=studio-host');
  assert.equal(state.navigation.options.replace, true);
  assert.equal(state.ConnectionStatus, 'disconnected');
  assert.equal(state.PendingTransitionId, null);
  assert.equal(state.WorkflowCompleted, false);
  assert.equal(updates.length, 2);
  assert.ok(updates.every(update => update.tool_call_id === 'original-tool-call'));
  assert.equal(updates[1].patch.refinement_pending, false);
  assert.deepEqual(messages, []);
});

for (const mismatch of [{target_app_id: 'other'}, {build_registry_id: 'other'},
  {source_chat_id: 'other'}, {app_id: 'other'}, {artifact_version_id: 'other'}, {workflow_id: 'ValueEngine'}]) {
  test(`chat refinement rejects a mismatched review successor ${JSON.stringify(mismatch)}`, async () => {
    const {state, updates, messages, queryResumeHandledRef} = await routeRevisionResult({
      execution_mode: 'coding_worker', coding_worker: {status: 'validated', metadata: {build_record_id: 'saved-candidate'}},
      review_continuation: {...reviewContinuation, ...mismatch},
    }, {artifactMessages: [reviewArtifact]});
    assert.equal(state.CurrentChatId, undefined);
    assert.equal(state.navigation, undefined);
    assert.equal(state.ConnectionStatus, undefined);
    assert.equal(queryResumeHandledRef.current, 'review-chat:AppReview');
    assert.match(messages[0].content, /next review does not match/);
    assert.ok(updates.some(update => update.patch?.refinement_error));
  });
}

test('failed review continuation keeps the preview and makes the unavailable next chat visible', async () => {
  const {state, updates, messages, queryResumeHandledRef} = await routeRevisionResult({
    execution_mode: 'coding_worker', coding_worker: {status: 'failed'},
    review_continuation_error: 'The saved draft is available, but its next review could not be opened.',
  }, {artifactMessages: [reviewArtifact]});
  assert.equal(state.CurrentChatId, undefined);
  assert.equal(state.navigation, undefined);
  assert.equal(state.ConnectionStatus, undefined);
  assert.equal(queryResumeHandledRef.current, 'review-chat:AppReview');
  assert.ok(updates.every(update => update.type === 'ui.update'));
  assert.match(messages[0].content, /next review could not be opened/);
});

test('late chat refinement completion cannot replace another conversation artifact', async () => {
  const {requests, updates, messages} = await routeRevisionResult(
    {execution_mode: 'coding_worker', coding_worker: {status: 'validated'}}, {abandonChat: true});
  assert.equal(requests.length, 1);
  assert.equal(updates.length, 0);
  assert.equal(messages.length, 0);
});

for (const bundlePatch of [{artifact_version_id: 'different'}, {build_family: 'workflow_bundle'}, {app_id: 'different'}]) {
  test(`chat refinement rejects mismatched saved bundle identity ${JSON.stringify(bundlePatch)}`, async () => {
    const {updates, messages} = await routeRevisionResult(
      {execution_mode: 'coding_worker', coding_worker: {status: 'validated'}}, {bundlePatch});
    assert.equal(updates.length, 0);
    assert.match(messages[0].content, /does not match the selected app and version/);
  });
}

for (const [mode, resultKey, statuses] of [
  ['coding_worker', 'coding_worker', ['validated', 'planned', 'failed']],
  ['surface_regeneration', 'surface_result', ['success', 'partial', 'failed']],
]) {
  for (const status of statuses) {
    test(`revision event opens the canonical workbench for ${mode} ${status} without rerunning or promoting`, async () => {
      const response = {execution_mode: mode, refinement_session_id: 'session-1',
        [resultKey]: {status, metadata: {build_record_id: 'saved-candidate'}, applied_files: {'page.json': 'after'}}};
      const {requests, updates, messages, state} = await routeRevisionResult(response);
      assert.equal(requests.length, 2);
      const trigger = JSON.parse(requests[0].options.body);
      assert.equal(trigger.source_chat_id, 'review-chat');
      assert.equal(trigger.build_registry_id, 'owned-build');
      assert.equal(trigger.trigger_payload.refinement_request.artifact_version_id, 'baseline');
      assert.equal(requests[1].url, '/api/studio/build/artifacts/baseline/bundle?build_registry_id=owned-build');
      assert.equal(updates.length, 1);
      assert.equal(updates[0].component_type, 'ReviewWorkspace');
      assert.equal(updates[0].workflow_name, 'ExampleBuilder');
      assert.equal(updates[0].display, 'artifact');
      assert.equal(updates[0].payload.awaiting_response, false);
      assert.equal(updates[0].payload.artifact_version_id, 'baseline');
      assert.equal(updates[0].payload.build_registry_id, 'owned-build');
      assert.deepEqual(updates[0].payload.generated_files, {'page.json': 'before'});
      assert.deepEqual(updates[0].payload.refinement_result, response);
      assert.equal(state.Loading, false);
      assert.equal(state.PendingWorkflowReply, null);
      assert.equal(state.CurrentChatId, undefined);
      assert.deepEqual(messages, []);
    });
  }
}

test('revision workflow and harness decisions retain their existing routing behavior', async () => {
  const workflow = await routeRevisionResult({execution_mode: 'workflow', chat_id: 'next-chat', workflow_id: 'DesignDocs'});
  assert.equal(workflow.requests.length, 1);
  assert.deepEqual(workflow.state.remembered, ['next-chat', 'DesignDocs']);
  assert.equal(workflow.updates.length, 0);
  const decision = {decision_id: 'choose-scope'};
  const harness = await routeRevisionResult({execution_mode: 'harness_decision', harness_decision: decision});
  assert.equal(harness.requests.length, 1);
  assert.deepEqual(harness.state.PendingHarnessDecision, decision);
  assert.equal(harness.updates.length, 0);
});

for (const options of [{triggerStatus: 409}, {bundleStatus: 403}]) {
  test(`revision errors reach the user without implying saved output was activated (${JSON.stringify(options)})`, async () => {
    const {updates, messages, state} = await routeRevisionResult({execution_mode: 'coding_worker', coding_worker: {status: 'planned'}}, options);
    assert.equal(updates.length, 0);
    assert.equal(messages.length, 1);
    assert.match(messages[0].content, /could not be started|result could not be opened/);
    assert.equal(state.Loading, false);
    assert.equal(state.PendingWorkflowReply, null);
  });
}

for (const workbenchUI of [null, {}, {component: 'ReviewWorkspace', workflow_name: ' '}]) {
  test(`revision rejects an absent review surface (${JSON.stringify(workbenchUI)})`, async () => {
    const {updates, messages} = await routeRevisionResult(
      {execution_mode: 'coding_worker', coding_worker: {status: 'planned'}}, {workbenchUI},
    );
    assert.equal(updates.length, 0);
    assert.match(messages[0].content, /no registered review surface/);
  });
}

for (const eventType of ['tool_call', 'ui.render']) {
  for (const outcome of ['accepted', 'offline', 401, 403, 404, 500, 'unconfirmed']) {
    test(`live ${eventType} requires HTTP acknowledgement without a socket (${outcome})`, async () => {
      const eventCase = chatPage.slice(chatPage.indexOf(`case '${eventType}': {`));
      const callback = eventCase.slice(eventCase.indexOf('const sendResponse ='), eventCase.indexOf('dynamicUIHandler.processUIEvent('));
      let token = 'expired-test-token';
      const requests = [];
      const sendResponse = vm.runInNewContext(`${callback}\nsendResponse;`, {
        wsRef: { current: null }, console: { warn() {} },
        api: { getHttpBaseUrl: () => 'https://fixture.invalid' },
        getAccessToken: () => token,
        submitToolCallResponse: (eventId, response, options) => submitToolCallResponse(eventId, response, {
          ...options,
          fetchImpl: async (...args) => {
            requests.push(args);
            if (outcome === 'offline') throw Error('offline');
            return Response.json({ status: outcome === 'accepted' ? 'success' : 'rejected' }, {
              status: typeof outcome === 'number' ? outcome : 200,
            });
          },
        }),
      });
      const handler = new DynamicUIHandler();
      let update;
      handler.uiUpdateCallbacks.add(value => { update = value; });
      await handler.processUIEvent({
        type: eventType, tool_name: 'ExistingReview', component: 'ExistingReview',
        component_type: 'ExistingReview', tool_call_id: 'owned-event', workflow_name: 'ExampleWorkflow',
        display: 'artifact', display_mode: 'artifact', awaiting_response: true, payload: {},
      }, sendResponse);
      token = 'refreshed-test-token';
      const submitted = update.onResponse({ status: 'submitted', action: 'continue' });
      if (outcome === 'accepted') await assert.doesNotReject(submitted);
      else await assert.rejects(submitted, /not accepted|no longer active|not confirm/);
      assert.equal(requests.length, 1);
      const [url, options] = requests[0];
      assert.equal(url, 'https://fixture.invalid/api/tool-call/respond');
      assert.equal(options.headers.Authorization, 'Bearer refreshed-test-token');
      assert.deepEqual(JSON.parse(options.body), {
        event_id: 'owned-event', response_data: { status: 'submitted', action: 'continue' },
      });
    });
  }
}

test('delayed approval failure is confined to the submitting chat, event and review', async () => {
  const start = chatPage.indexOf('  const handleAgentAction = async');
  const end = chatPage.indexOf('  const handleAppClick =', start);
  assert.ok(start > 0 && end > start);
  const action = {type: 'tool_call_response', tool_call_id: 'event-a', response: {action: 'approve'},
    payload: {component_type: 'ApprovalCard', display: 'inline', review_id: 'review-a'}};
  for (const step of ['same chat', 'switched chat', 'switched mode', 'switched before render']) {
    const currentChatIdRef = {current: 'a'}, conversationModeRef = {current: 'workflow'};
    const patches = [], updates = [], broadcasts = [];
    let reject;
    const handle = vm.runInNewContext(chatPage.slice(start, end) + '\nhandleAgentAction;', {
      currentChatIdRef, conversationModeRef, activeGeneralChatIdRef: {current: 'other'},
      api: {}, getAccessToken: () => null,
      submitToolCallResponse: () => new Promise((_, fail) => { reject = fail; }),
      setMessagesWithLogging: update => updates.push(update),
      dynamicUIHandler: {notifyUIUpdate: value => broadcasts.push(value)},
      patchToolCallMessage: (message, id, patch) => { patches.push([message.id, id, patch.error]); return message; },
    });
    const pending = handle(action);
    if (step === 'switched chat') currentChatIdRef.current = 'b';
    if (step === 'switched mode') conversationModeRef.current = 'ask';
    reject(new Error('Unconfirmed'));
    assert.equal(await pending, false);
    if (step === 'switched before render') currentChatIdRef.current = 'b';
    const tool = {tool_call_id: 'event-a', payload: action.payload};
    const messages = [
      {id: 1, toolCall: tool},
      {id: 2, toolCall: {...tool, payload: {...action.payload, review_id: 'review-b'}}},
      {id: 3, toolCall: {...tool, tool_call_id: 'event-b'}},
      {id: 4, toolCall: tool, tool_call_completed: true},
      {id: 5, toolCall: {...tool, response_available: false}},
    ];
    for (const update of updates) assert.equal(update(messages).length, messages.length);
    assert.deepEqual(broadcasts, []);
    assert.deepEqual(patches, step === 'same chat' ? [[1, 'event-a', 'Unconfirmed']] : [], step);
  }
});

for (const outcome of ['accepted', 'rejected', 'missing event']) {
  test(`reopened artifact panel requires acknowledgement (${outcome})`, async () => {
    let requests = 0;
    const review = {tool_name:'review', tool_call_id:outcome === 'missing event' ? null : 'active-event',
      display:'artifact',response_available:true,payload:{interaction_type:'ui_tool'}};
    const {messages} = restore(review, {send:(id, data, options) => submitToolCallResponse(id, data, {
      ...options, fetchImpl: async () => {
        requests += 1;
        return Response.json({ status: outcome === 'accepted' ? 'success' : 'rejected' });
      },
    })});
    const {onResponse} = messages[0].toolCall;
    if (outcome === 'missing event') {
      assert.equal(onResponse, null);
      assert.equal(requests, 0);
      return;
    }
    const submitted = onResponse({ action: 'continue' });
    assert.ok(submitted instanceof Promise);
    if (outcome === 'accepted') assert.equal(await submitted, true);
    else await assert.rejects(submitted, /no longer active|not confirm/);
    assert.equal(requests, 1);
  });
}

for (const method of ['handleToolCall', 'handleUIRender']) {
  for (const result of [false, true, 'missing']) {
    test(`${method} propagates review acceptance (${result})`, async () => {
      const handler = new DynamicUIHandler();
      let update;
      handler.uiUpdateCallbacks.add(value => { update = value; });
      await handler[method]({
        tool_name: 'ConceptBlueprint', component: 'ConceptBlueprint', component_type: 'ConceptBlueprint',
        tool_call_id: 'review-event', workflow_name: 'ValueEngine', display: 'artifact',
        display_mode: 'artifact', awaiting_response: true, interaction_type: 'ui_tool', payload: {},
      }, result === 'missing' ? undefined : async () => result);
      if (result === true) await assert.doesNotReject(update.onResponse({ action: 'approve' }));
      else await assert.rejects(update.onResponse({ action: 'approve' }), /not accepted|unavailable/);
    });
  }

  test(`${method} returns only the user response, not the displayed artifact`, async () => {
    const handler = new DynamicUIHandler();
    let update;
    let submitted;
    handler.uiUpdateCallbacks.add(value => { update = value; });
    await handler[method]({
      tool_name: 'AppWorkbench', component: 'AppWorkbench', component_type: 'AppWorkbench',
      tool_call_id: 'event-1', workflow_name: 'AppGenerator', display: 'artifact',
      display_mode: 'artifact', awaiting_response: true, interaction_type: 'ui_tool',
      payload: { generated_files: { 'huge.txt': 'x'.repeat(100000) } },
    }, response => { submitted = response; });
    await update.onResponse({ status: 'submitted', action: 'download_complete' });
    assert.equal(submitted.tool_call_id, 'event-1');
    assert.deepEqual(submitted.response, { status: 'submitted', action: 'download_complete' });
    assert.equal(submitted.payload, undefined);
    assert.ok(JSON.stringify(submitted).length < 1000);
  });
}

const transcriptSanitizer = chatPage.slice(
  chatPage.indexOf('  const sanitizeVisibleWorkflowMessages ='),
  chatPage.indexOf('  const isAskModeWorkflowLeak ='),
);
const transcriptMerge = chatPage.slice(
  chatPage.indexOf('  const mergeWorkflowTranscriptMessages ='),
  chatPage.indexOf('  const persistWorkflowTranscriptSnapshot ='),
);
const transcript = vm.runInNewContext(
  transcriptSanitizer + transcriptMerge + '\n({sanitizeVisibleWorkflowMessages,mergeWorkflowTranscriptMessages});',
  {useCallback:fn=>fn,shouldSuppressHiddenWorkflowMessage:()=>false},
);
const reviewMessage = (id, content = '', completed = false) => ({
  id: 'tool-call-' + id, sender: 'agent', agentName: 'ReviewAgent', content,
  tool_call_completed: completed,
  toolCall: {tool_name:'ApprovalCard',component_type:'ApprovalCard',tool_call_id:id,
    workflow_name:'DesignDocs',display:'inline',payload:{review_id:id,title:'Review '+id}},
  metadata:{toolCallId:id,tool_call_id:id,workflow_name:'DesignDocs',display:'inline'},
});

for (const content of ['', 'Review the updated design.']) {
  test('transcript retains distinct approval events with identical ' + (content ? 'text' : 'empty text'), () => {
    const previous = reviewMessage('previous', content, true);
    const pending = reviewMessage('revised', content);
    for (const result of [
      transcript.sanitizeVisibleWorkflowMessages([previous,pending]),
      transcript.mergeWorkflowTranscriptMessages([previous],[pending]),
    ]) {
      assert.equal(result.length,2);
      assert.equal(result[0],previous);
      assert.equal(result[1],pending);
      assert.equal(result[0].tool_call_completed,true);
      assert.equal(result[1].tool_call_completed,false);
    }
  });
}

test('only a matching live socket can restore a pending inline review from a replay boundary', async () => {
  const source = await fs.readFile(path.resolve(shell, '../chat-ui/src/components/chat/inlineSurfaces.js'), 'utf8');
  const restoreInlineReviews = vm.runInNewContext(source.replace(/^import .*;$/gm, '')
    .replaceAll('export function ', 'function ') + '\nrestoreInlineReviews;');
  const start = chatPage.indexOf('          onMessage: (data) => {', chatPage.indexOf('connection = api.createWebSocketConnection('));
  const callback = chatPage.slice(start, chatPage.indexOf('          onError:', start));
  const connection = {chatId:'original'};
  const wsRef = {current:connection};
  const currentChatIdRef = {current:connection.chatId};
  const reviewOwnerRef = {current:{app_id:'app',user_id:'owner'}};
  const currentWorkflowNameRef = {current:'DesignDocs'};
  const conversationModeRef = {current:'workflow'};
  const pending = [], received = [];
  const {onMessage} = vm.runInNewContext('({' + callback + '})', {
    connection, wsRef, currentChatIdRef, currentWorkflowNameRef, reviewOwnerRef, conversationModeRef,
    currentAppId:'app', currentUserId:'owner', workflowName:'DesignDocs', restoreInlineReviews,
    handleIncomingRef:{current:event=>received.push(event)}, setMessagesWithLogging:fn=>pending.push(fn),
  });
  const tool = {...reviewMessage('old').toolCall, awaiting_response:true, response_available:false,
    tool_call_status:'pending', tool_call_completed:false};
  const entry = value => ({role:'assistant', metadata:{tool_call:value}});
  const boundary = (...events) => ({type:'chat.resume_boundary',data:{chat_id:'original',ag2_resume:{events}}});
  const frame = boundary(entry(tool),entry(tool));
  let rows = [];
  const flush = () => { while (pending.length) rows = pending.shift()(rows); };
  const send = packet => { onMessage(packet); flush(); };
  send({...frame,type:'chat.text'});
  send({...frame,chat_id:'other'});
  send(boundary({content:JSON.stringify(entry(tool))}, {...entry(tool),role:'user'},
    ...[{app_id:'other'}, {user_id:'other'}, {chat_id:'other'}, {workflow_name:'other'},
      {tool_call_id:''}, {display:'artifact'}, {awaiting_response:false}, {tool_call_status:'cancelled'},
      {payload:{interaction_type:'ui_surface'}}].map(value=>entry({...tool,...value}))));
  onMessage(frame);
  wsRef.current = {chatId:'original'};
  flush();
  send(frame);
  wsRef.current = connection;
  for (const [ref, stale] of [[currentChatIdRef,'other'],[currentWorkflowNameRef,'other'],
    [reviewOwnerRef,{app_id:'app',user_id:'other'}],[conversationModeRef,'ask']]) {
    const active = ref.current;
    onMessage(frame);
    ref.current = stale;
    flush();
    ref.current = active;
  }
  assert.equal(rows.length,0);
  conversationModeRef.current = 'ask';
  send(boundary(entry({...tool, user_id:'other'}), entry({...tool, display:'artifact'})));
  assert.equal(connection.askReviews, null);
  send(frame);
  send(frame);
  send(boundary());
  assert.deepEqual([...connection.askReviews.ids.keys()], ['old']);
  assert.equal(connection.askReviews.ids.get('old').reviewId, 'old');
  assert.equal(connection.askReviews.ids.get('old').available, false);
  assert.equal(rows.length,0);
  send(boundary(entry({...tool,tool_call_completed:true,tool_call_status:'responded'})));
  send(frame);
  assert.equal(connection.askReviews.ids.get('old').completed, true);
  send({type:'chat.resume_boundary',data:{chat_id:'original',ag2_resume:{start_index:0,events:[]}}});
  assert.equal(connection.askReviews, null);
  connection.awaitingAskReplay = true;
  const ack = {type:'chat.context_switched',data:{from_chat_id:'original',to_chat_id:'original',
    app_id:'app',workflow_name:'DesignDocs'}};
  received.length = 0;
  send({...ack,data:{...ack.data,app_id:'other'}});
  assert.equal(received.length,0);
  assert.equal(conversationModeRef.current,'ask');
  onMessage(ack);
  assert.equal(received[0],ack);
  send(frame);
  assert.equal(connection.awaitingAskReplay,false);
  send(frame);
  assert.equal(rows.length,1);
  assert.equal(rows[0].toolCall.response_available,false);
  assert.equal(rows[0].toolCall.tool_call_id,'old');
  const fresh = {...tool,...reviewMessage('fresh').toolCall,response_available:true};
  send(boundary(entry(fresh)));
  assert.equal(rows.length,2);
  assert.equal(rows[1].toolCall.response_available,true);
  const live = rows[1];
  live.toolCall.onResponse = () => {};
  send(boundary(entry(fresh)));
  assert.equal(rows[1],live);
  send(boundary(entry({...fresh,response_available:undefined})));
  assert.equal(rows[1].toolCall.response_available,false);
  assert.equal(rows[1].toolCall.onResponse,null);
  send(boundary(entry({...tool,tool_call_completed:true,tool_call_status:'responded'})));
  send(boundary(entry({...tool,response_available:true})));
  assert.equal(rows.length,2);
  assert.equal(rows[0].tool_call_completed,true);
  assert.equal(transcript.mergeWorkflowTranscriptMessages(rows,[reviewMessage('old')])[0].tool_call_completed,true);
});

test('a chat-only snapshot cannot restore actionable inline approvals', async () => {
  const source = await fs.readFile(path.resolve(shell, '../chat-ui/src/session/chatSessionStorage.js'), 'utf8');
  const read = vm.runInNewContext(source.slice(source.indexOf('export const readStoredWorkflowTranscriptSnapshot'),
    source.indexOf('export const writeStoredWorkflowTranscriptSnapshot')).replace('export ', '') +
    '\nreadStoredWorkflowTranscriptSnapshot;', {
      readJsonValue:()=>({messages:[reviewMessage('pending'),reviewMessage('done','',true),{content:'other'}]}),
      getWorkflowTranscriptSnapshotKey:id=>id, logChatPersistence:()=>{}, summarizeWorkflowTranscriptSnapshot:()=>{},
    });
  const {messages} = read('chat');
  assert.equal(messages.length,2);
  assert.equal(messages[0].toolCall.tool_call_id,'done');
  assert.equal(messages[1].content,'other');
});

test('Ask requests one server replay for an inline review missing from the selected chat cache', async () => {
  const storage = await fs.readFile(path.resolve(shell, '../chat-ui/src/session/chatSessionStorage.js'), 'utf8');
  const controller = await fs.readFile(path.resolve(shell, '../chat-ui/src/hooks/useConversationModeController.js'), 'utf8');
  const source = storage.slice(storage.indexOf('export const readStoredWorkflowTranscriptSnapshot'),
    storage.indexOf('export const writeStoredWorkflowTranscriptSnapshot')).replace('export ', '')
    + controller.slice(controller.indexOf('const scoreWorkflowTranscriptMessages ='), controller.indexOf('const filterArtifactPanelMessages ='))
    + controller.slice(controller.indexOf('  const resumeWorkflowSession ='), controller.indexOf('  const handleSelectWorkflowSession ='));
  const empty = () => {};
  const row = reviewMessage('pending');
  const text = {content:'prior turn'};
  const socketHint = status => ({app_id:'app', user_id:'owner', chat_id:'chat', workflow_name:'DesignDocs',
    ids:new Map([['pending', {reviewId:'pending',available:true,...status}]])});
  const hint = socketHint({});
  const inactive = {...row,toolCall:{...row.toolCall,response_available:false}};
  for (const [name, memory, saved, replay, current = 'chat', sent = true, askReviews] of [
    ['no snapshot', [], null, true, 'chat', true, hint],
    ['no hint', [], null, false],
    ['failed switch', [], null, true, 'chat', false, hint],
    ['same live review', [row], null, false, 'chat', true, hint],
    ['different review', [row], null, true, 'chat', true, socketHint({reviewId:'revised'})],
    ['revoked', [row], null, true, 'chat', true, socketHint({available:false})],
    ['no longer pending', [row], null, true, 'chat', true, socketHint({completed:true})],
    ['completed without cache', [], null, false, 'chat', true, socketHint({completed:true})],
    ['inactive now live', [inactive], null, true, 'chat', true, hint],
    ['same inactive', [inactive], null, false, 'chat', true, socketHint({available:false})],
    ...['app_id','user_id','chat_id','workflow_name'].map(key =>
      ['other ' + key, [], null, false, 'chat', true, {...hint,[key]:'other'}]),
    ['cold', [], {}, true],
    ['only text', [text], {}, true],
    ['other event', [reviewMessage('previous')], {}, true],
    ['other chat in memory', [row], {}, true, 'elsewhere'],
    ['warm', [row], {}, false],
    ['unrelated snapshot', [], {chatId:'elsewhere'}, false],
    ['wrong workflow', [], {workflowName:'other'}, false],
    ['completed', [], {messages:[reviewMessage('pending','',true)]}, false],
    ['disconnected', [], {}, true, 'chat', false],
  ]) {
    const policy = {current:{suppressHistoryReplay:true}}, handled = {current:null};
    const pending = {current:false}, switches = [], visible = [];
    const currentChatIdRef = {current};
    const connection = {chatId:current,askReviews};
    const resume = vm.runInNewContext(source + '\nresumeWorkflowSession;', {
      wsRef:{current:connection}, currentAppId:'app', currentUserId:'owner',
      readJsonValue:()=>saved === null ? null : ({chatId:'chat',workflowName:'DesignDocs',messages:[row,text],...saved}),
      getWorkflowTranscriptSnapshotKey:id=>id, logChatPersistence:empty, summarizeWorkflowTranscriptSnapshot:empty,
      summarizeWorkflowMessages:rows=>({total:rows.length,uiMessageCount:rows.filter(m=>m.toolCall).length}),
      useCallback:fn=>fn, currentChatIdRef, currentWorkflowName:'DesignDocs', currentWorkflowNameRef:{current:'DesignDocs'},
      workflowMessagesSharedRef:{current:memory}, workflowMessagesCacheRef:{current:[]},
      generalMessagesCacheRef:{current:[]}, messagesRef:{current:[]}, workflowReplayPendingRef:pending,
      workflowConnectReplayPolicyRef:policy, queryResumeHandledRef:handled, artifactRevisionRef:{current:0},
      sanitizeVisibleWorkflowMessages:rows=>rows, setMessagesWithLogging:rows=>visible.push(...rows),
      sendWsMessage:event=>{switches.push(event);return sent;}, setCurrentChatId:id=>{currentChatIdRef.current=id;},
      rememberWorkflowChat:empty, setActiveChatId:empty, setCurrentWorkflowName:empty, setActiveWorkflowName:empty,
      setConversationMode:empty, restoreStoredArtifactForChat:null, hydrateServerArtifactForChat:null,
    });
    assert.equal(resume('chat','DesignDocs',{replayOnSwitch:false}),sent,name);
    assert.equal(switches.length,1,name);
    assert.equal(switches[0].chat_id,'chat',name);
    assert.equal(switches[0].replay_on_switch,replay,name);
    assert.equal(Boolean(policy.current?.suppressHistoryReplay),!replay,name);
    assert.equal(handled.current,sent ? 'chat:DesignDocs' : null,name);
    assert.equal(pending.current,sent && replay,name);
    if (askReviews) {
      assert.equal(connection.askReviews, sent ? null : askReviews, name);
      assert.equal(Boolean(connection.awaitingAskReplay), sent && replay, name);
    }
    if (name === 'same inactive') assert.equal(visible[0], inactive);
    if (replay) assert.equal(visible.length, 0, name);
    if (name === 'warm' || name === 'same live review') assert.equal(visible[0],row);
    else assert.ok(!visible.includes(row),name);
  }
});

test('Ask stays open when a revoked review cannot be revalidated on either return path', async () => {
  const source = await fs.readFile(path.resolve(shell, '../chat-ui/src/hooks/useConversationModeController.js'), 'utf8');
  const empty = () => {};
  const controller = vm.runInNewContext(source.slice(source.indexOf('const scoreWorkflowTranscriptMessages ='))
    .replace('export function ', 'function ') + '\nuseConversationModeController;', {
    useCallback:fn=>fn, logChatPersistence:empty, summarizeWorkflowMessages:rows=>({total:rows.length,uiMessageCount:0}),
    readStoredWorkflowTranscriptSnapshot:()=>null, getStoredWorkflowChatId:()=>null, getStoredActiveChatId:()=>null,
    getStoredActiveWorkflowName:()=>null, setStoredActiveChatId:empty, setStoredActiveWorkflowName:empty,
    buildWorkflowResolutionCandidates:()=>['DesignDocs'], resolveWorkflowForChat:async()=>({workflowName:'DesignDocs'}),
    summarizeWorkflowTranscriptSnapshot:empty,summarizeArtifactWorkspaceSnapshot:empty,
    readStoredArtifactWorkspaceSnapshot:()=>null, URLSearchParams, setTimeout:empty,
  });
  for (const routed of [true,false]) {
    const modes = [], visible = [], requests = [];
    const row = reviewMessage('revoked');
    const askReviews = {app_id:'app',user_id:'owner',chat_id:'chat',workflow_name:'DesignDocs',
      ids:new Map([['revoked',{reviewId:'revoked',available:false}]])};
    const {handleConversationModeChange} = controller({
      currentAppId:'app',currentUserId:'owner',currentChatId:'chat',currentChatIdRef:{current:'chat'},
      currentWorkflowName:'DesignDocs',activeWorkflowName:'DesignDocs',currentWorkflowNameRef:{current:'DesignDocs'},
      resolveKnownWorkflowName:x=>x,workflowConfigLoaded:true,workflowConfig:{resolveKnownWorkflowName:x=>x}, applySessionRouterState:empty,
      api:{get:async()=>routed ? {session_state:{current_chat_id:'chat',current_workflow_id:'DesignDocs'}} : {}},
      refreshWorkflowSessions:empty,artifactWorkspaceSnapshotRef:{current:null},surfaceStateRef:{current:null},
      modeChangeInProgressRef:{current:false},setModeChangePending:empty,conversationMode:'ask',
      workflowMessagesSharedRef:{current:[row]},workflowMessagesCacheRef:{current:[row]},workflowMessages:[row],
      messagesRef:{current:[]},generalMessagesCacheRef:{current:[]},sanitizeVisibleWorkflowMessages:rows=>rows,
      workflowConnectReplayPolicyRef:{current:null},workflowReplayPendingRef:{current:false},
      wsRef:{current:{chatId:'chat',askReviews}}, sendWsMessage:event=>{requests.push(event); return false;},
      rememberWorkflowChatSession:empty,setActiveChatId:empty,setCurrentChatId:empty,setActiveWorkflowName:empty,
      setCurrentWorkflowName:empty,setConversationMode:mode=>modes.push(mode),setMessagesWithLogging:x=>visible.push(x),
    });
    await handleConversationModeChange('workflow');
    assert.deepEqual(requests.map(r=>[r.chat_id,r.replay_on_switch]), [['chat',true]]);
    assert.deepEqual([modes, visible],[[],[]]);
  }
});

test('same-event transcript replay still updates one card and preserves its message identity', () => {
  const initial = reviewMessage('same');
  const replay = {...reviewMessage('same','',true),id:'replayed-message'};
  const result = transcript.mergeWorkflowTranscriptMessages([initial],[replay]);
  assert.equal(result.length,1);
  assert.equal(result[0].id,initial.id);
  assert.equal(result[0].tool_call_completed,true);
  assert.equal(result[0].toolCall,replay.toolCall);
});

test('workflow text dedup remains limited to settled adjacent agent text', () => {
  const first = {id:'first',sender:'agent',agentName:'ReviewAgent',content:'Same text'};
  const duplicate = {...first,id:'duplicate'};
  assert.equal(transcript.sanitizeVisibleWorkflowMessages([first,duplicate]).length,1);
  for (const boundary of [
    {toolCall:reviewMessage('review').toolCall},
    {metadata:{event_type:'activity'}},
    {isThinking:true},
    {__streaming:true},
    {sender:'user'},
  ]) {
    assert.equal(transcript.sanitizeVisibleWorkflowMessages([first,{...duplicate,...boundary}]).length,2);
    assert.equal(transcript.sanitizeVisibleWorkflowMessages([{...first,...boundary},duplicate]).length,2);
  }
});

test('Request changes keeps the revised inline approval actionable without reloading', async t => {
  const interfaceSource = await fs.readFile(path.resolve(shell,'../chat-ui/src/components/chat/ChatInterface.jsx'),'utf8');
  const renderer = interfaceSource.slice(interfaceSource.indexOf('const ToolCallRenderer ='),
    interfaceSource.indexOf('const ModernChatInterface ='));
  const fixture = await build({
    stdin:{resolveDir:shell,loader:'jsx',contents:`
      import React,{useCallback,useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import ApprovalCard from ${JSON.stringify(path.resolve(shell,'../chat-ui/src/core/ui/ApprovalCard.js'))};
      import {buildInlineToolCallMessageFromEvent,designPermissionsBreakdownMessage,upsertInlineToolCallMessage} from ${JSON.stringify(path.resolve(shell,'../chat-ui/src/components/chat/inlineSurfaces.js'))};
      import {submitToolCallResponse} from ${JSON.stringify(path.resolve(shell,'../chat-ui/src/adapters/uiToolResponse.js'))};
      const UIToolRenderer=({event,onResponse})=><ApprovalCard payload={event.payload} workflowName={event.workflow_name} onResponse={onResponse}/>;
      ${renderer}
      function Fixture(){
        const [messages,setMessages]=useState([]);
        const [artifact,setArtifact]=useState(null);
        const shouldSuppressHiddenWorkflowMessage=()=>false;
        ${transcriptSanitizer}
        ${transcriptMerge}
        window.deliverReview=event=>setMessages(previous=>sanitizeVisibleWorkflowMessages(
          upsertInlineToolCallMessage(previous,buildInlineToolCallMessageFromEvent(event,'DesignDocs'))));
        return <main>{messages.map(message=><section key={message.id} data-event={message.toolCall.tool_call_id}>
          <ToolCallRenderer ToolRenderer={UIToolRenderer} toolCall={message.toolCall} isCompleted={message.tool_call_completed}
            onViewPermissionsBreakdown={setArtifact}
            onResponse={async response=>{
              await submitToolCallResponse(message.toolCall.tool_call_id,response);
              setMessages(previous=>previous.map(item=>item.id===message.id?{...item,tool_call_completed:true}:item));
            }}/>
        </section>)}{artifact && <aside aria-label="Artifact"><UIToolRenderer key={artifact.id} event={artifact.toolCall}/></aside>}</main>;
      }
      createRoot(document.getElementById('root')).render(<Fixture/>);
    `},
    bundle:true,write:false,format:'esm',jsx:'automatic',loader:{'.js':'jsx','.css':'empty','.png':'dataurl'},
    nodePaths:[path.join(shell,'node_modules')],
    alias:{react:path.join(shell,'node_modules/react'),'react-dom':path.join(shell,'node_modules/react-dom')},
  });
  const requests=[];
  const server=http.createServer(async(req,res)=>{
    if(req.url==='/api/tool-call/respond'){
      let body='';for await(const chunk of req) body+=chunk;
      requests.push(JSON.parse(body));
      res.setHeader('Content-Type','application/json');res.end('{"status":"success"}');return;
    }
    const script=req.url==='/fixture.js';
    res.setHeader('Content-Type',script?'text/javascript':'text/html');
    res.end(script?fixture.outputFiles[0].text:'<!doctype html><div id="root"></div><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const browser=await chromium.launch({headless:true});
  t.after(async()=>{await browser.close();await new Promise(resolve=>{server.closeAllConnections();server.close(resolve);});});
  const page=await browser.newPage();
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto('http://127.0.0.1:'+server.address().port);
  await page.waitForFunction(()=>typeof window.deliverReview==='function');
  const event=id=>({type:'chat.tool_call',tool_call_id:id,tool_name:'ApprovalCard',component_type:'ApprovalCard',
    agent:'ReviewAgent',workflow_name:'DesignDocs',display:'inline',awaiting_response:true,
    payload:{review_id:id,title:'Review '+id,summary:'Check this revision.'}});
  await page.evaluate(event=>window.deliverReview(event),event('original'));
  await page.locator('[data-event="original"]').getByTestId('approval-action-request_changes').click();
  await expect(page.locator('[data-event="original"]').getByLabel('Completed',{exact:true})).toBeVisible();
  await page.evaluate(event=>window.deliverReview(event),event('revised'));
  const revised=page.locator('[data-event="revised"]');
  await expect(revised.getByTestId('approval-action-approve')).toBeVisible();
  await page.evaluate(event=>window.deliverReview(event),event('revised'));
  await expect(revised).toHaveCount(1);
  await expect(page.locator('[data-event="original"]').getByLabel('Completed',{exact:true})).toBeVisible();
  await revised.getByTestId('approval-action-approve').click();
  await expect(revised.getByLabel('Completed',{exact:true})).toBeVisible();
  assert.deepEqual(requests.map(request=>[request.event_id,request.response_data.action]),
    [['original','request_changes'],['revised','approve']]);
  for (const width of [1280, 390]) {
    await page.setViewportSize({width, height: 800});
    const id = 'permissions-' + width;
    const permissions = {...event(id), tool_name:'save_design_docs_bundle', payload:{
      review_id:id, title:'Review app permissions',
      checkpoints:['Internal policy detail'],
      permissions_breakdown:{features:['Reports'],access:['Reader can read reports.']},
      actions:[
        {id:'approve',label:'Approve permissions',approved:true,payload:{review_id:id}},
        {id:'request_changes',label:'Request changes',approved:false,payload:{review_id:id}},
      ],
    }};
    await page.evaluate(value=>window.deliverReview(value),permissions);
    const inline = page.locator('[data-event="' + id + '"]');
    await expect(inline.getByText('Reader can read reports.')).toHaveCount(0);
    await expect(inline.getByLabel('Requested changes')).toHaveCount(0);
    const count = requests.length;
    await inline.getByRole('button',{name:'View breakdown'}).click();
    const artifact = page.getByRole('complementary',{name:'Artifact'});
    await expect(artifact.getByText('Reader can read reports.')).toBeVisible();
    await expect(artifact.getByText('Internal policy detail')).toBeHidden();
    await expect(artifact.getByRole('button',{name:'Approve permissions'})).toHaveCount(0);
    await artifact.getByText('Technical details').click();
    await expect(artifact.getByText('Internal policy detail')).toBeVisible();
    assert.equal(requests.length,count);
    if (width === 390) {
      await inline.getByRole('button',{name:'Request changes'}).click();
      await expect(inline.getByRole('button',{name:'Send requested changes'})).toBeDisabled();
      await inline.getByLabel('Requested changes').fill('Keep reader access private.');
      await inline.getByRole('button',{name:'Send requested changes'}).click();
    } else {
      await inline.getByRole('button',{name:'Approve permissions'}).click();
    }
    await expect(inline.getByLabel('Completed',{exact:true})).toBeVisible();
    assert.equal(requests.at(-1).event_id,id);
    assert.equal(requests.at(-1).response_data.review_id,id);
    if (width === 390) assert.equal(requests.at(-1).response_data.rationale,'Keep reader access private.');
  }
  assert.deepEqual(errors,[]);
});

test('WorkflowPlanReview revalidates the same chat on Ask return without replay', async t => {
  const source = chatPage.replaceAll('\r\n','\n');
  function callback(name) {
    const start = source.indexOf('  const '+name+' = useCallback(');
    const end = source.indexOf('\n\n', source.indexOf('\n  }, [', start));
    assert.ok(start >= 0 && end > start);
    return source.slice(start,end);
  }
  const ui = path.resolve(shell,'../chat-ui/src');
  const entry = await build({
    stdin:{loader:'jsx',resolveDir:shell,contents:`
      import React, {useCallback,useRef,useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import {useConversationModeController} from '../chat-ui/src/hooks/useConversationModeController.js';
      import {projectSavedArtifact} from '../chat-ui/src/components/chat/inlineSurfaces.js';
      import {isCanvasDisplay} from '../chat-ui/src/state/uiSurfaceReducer.js';
      import {WorkflowToolSurface} from '../chat-ui/src/core/ui/UIToolRenderer.jsx';
      import WorkflowPlanReview from '../factory_app/workflows/AgentGenerator/ui/WorkflowPlanReview.jsx';
      const currentChatId='plan-chat', currentWorkflowName='AgentGenerator', currentAppId='factory', currentUserId='owner';
      const snapshot={tool_name:'show_workflow_plan',component_type:'WorkflowPlanReview',tool_call_id:'plan-1',
        workflow_name:currentWorkflowName,display:'artifact',response_available:true,
        payload:{review_id:'review-1',title:'Approve workflow',interaction_type:'ui_tool',awaiting_response:true}};
      const empty=()=>{}, identity=x=>x;
      window.sent=[];window.switches=[];window.reads=0;
      const submitToolCallResponse=async (id,response)=>{window.sent.push({id,response});return true;};
      const api={get:async()=>{window.reads++;return new Promise(resolve=>{
        window.reply=available=>resolve({exists:true,last_artifact:{...snapshot,response_available:available}});
      })}};
      const getAccessToken=empty, getStoredArtifactPanelOpen=()=>true, readStoredCurrentArtifact=()=>snapshot,
        readStoredLastArtifact=empty, writeStoredLastArtifact=empty, writeStoredCurrentArtifact=empty,
        setLayoutMode=empty, setIsSidePanelOpen=empty, dispatchSurfaceEvent=empty, resolveKnownWorkflowName=identity,
        setBoundChatModels=empty,observeSessionMeta=empty,isFailedWorkflowSession=()=>false,setChatExists=empty,
        logChatPersistence=empty;
      function App(){
        const [conversationMode,setConversationMode]=useState('workflow');
        const [currentArtifactMessages,setCurrentArtifactMessages]=useState([{toolCall:{...snapshot,
          onResponse:r=>submitToolCallResponse(snapshot.tool_call_id,r)}}]);
        const currentArtifactMessagesRef=useRef(currentArtifactMessages);
        currentArtifactMessagesRef.current=currentArtifactMessages;
        const currentChatIdRef=useRef(currentChatId),artifactRevisionRef=useRef(1),reviewContinuationRef=useRef(null),
          artifactCacheValidRef=useRef(true),lastArtifactEventRef=useRef('plan-1'),artifactAutoClearRef=useRef(false),
          artifactRestoredOnceRef=useRef(true),chatMetaHydrationInFlightRef=useRef(new Map()),
          chatMetaHydrationMissedAtRef=useRef(new Map()),chatMetaHydratedRef=useRef(new Set([
            JSON.stringify([currentAppId,currentUserId,currentWorkflowName,currentChatId])]));
        ${callback('restoreStoredArtifactForChat')}
        ${callback('cacheServerLastArtifact')}
        ${callback('hydrateServerArtifactForChat')}
        window.receive=available=>cacheServerLastArtifact({...snapshot,response_available:available});
        const {ensureGeneralMode,resumeWorkflowSession}=useConversationModeController({
          currentChatId,currentChatIdRef,currentWorkflowName,currentWorkflowNameRef:useRef(currentWorkflowName),
          conversationMode,setConversationMode,currentArtifactMessages,setCurrentArtifactMessages,
          artifactWorkspaceSnapshotRef:useRef({}),isSidePanelOpen:true,setIsSidePanelOpen,refreshGeneralSessions:empty,
          artifactRevisionRef,restoreStoredArtifactForChat,hydrateServerArtifactForChat,
          setCurrentChatId:empty,setActiveChatId:empty,setActiveWorkflowName:empty,setCurrentWorkflowName:empty,
          rememberWorkflowChatSession:empty,sanitizeVisibleWorkflowMessages:x=>x||[],setMessagesWithLogging:empty,
          workflowMessagesSharedRef:useRef([]),workflowMessagesCacheRef:useRef([]),workflowReplayPendingRef:useRef(false),
          messagesRef:useRef([]),generalMessagesCacheRef:useRef([]),
          sendWsMessage:event=>{window.switches.push(event);return true;},
        });
        const tool=currentArtifactMessages[0]?.toolCall;
        if(conversationMode==='ask') return <button onClick={()=>resumeWorkflowSession(currentChatId,currentWorkflowName,
          {replayOnSwitch:false})}>Return to workflow</button>;
        return <><button onClick={()=>ensureGeneralMode()}>Ask</button>
          <WorkflowToolSurface event={tool} onResponse={tool.onResponse}
            uiToolRenderer={(event,respond)=><WorkflowPlanReview payload={event.payload} onResponse={respond}/>}/>
        </>;
      }
      createRoot(document.getElementById('root')).render(<App/>);
    `},bundle:true,write:false,format:'iife',jsx:'automatic',loader:{'.js':'jsx','.css':'empty','.png':'dataurl'},
    nodePaths:[path.join(shell,'node_modules')],
    alias:reactAlias, define:{'import.meta':'{}'},
    plugins:[{name:'isolated-workflow-surface',setup(builder){
      builder.onResolve({filter:/^@mozaiks\/chat-ui$|ChatUIContext$|PrimitiveRenderer$|utils\/resolveWorkflow$/},
        args=>({path:args.path,namespace:'fixture'}));
      builder.onLoad({filter:/.*/,namespace:'fixture'},args=>({resolveDir:ui,contents:
        args.path==='@mozaiks/chat-ui' ? "export {default as ApprovalCard} from './core/ui/ApprovalCard.js'; export const DiagramViewer=()=>null;" :
        "export const useChatUI=()=>({}); export default ()=>null;"}));
    }}],
  });
  const browser=await chromium.launch({headless:true});
  t.after(()=>browser.close());
  for(const scenario of ['approved','denied','newer-denial']){
    const page=await browser.newPage();
    const errors=[];
    page.on('pageerror',err=>errors.push(err.message));
    await page.route('http://localhost/',route=>route.fulfill({contentType:'text/html',body:'<div id="root"></div>'}));
    await page.goto('http://localhost/');
    await page.addScriptTag({content:entry.outputFiles[0].text});
    const approve=page.getByTestId('approval-action-approve');
    await expect(approve).toBeEnabled();
    await page.getByRole('button',{name:'Ask',exact:true}).click();
    await page.getByRole('button',{name:'Return to workflow'}).click();
    await page.waitForFunction(()=>window.reads===1 && window.reply!==undefined,null,{timeout:3000});
    assert.equal(await page.evaluate(()=>window.switches.at(-1).replay_on_switch),false);
    await expect(page.getByLabel('Inactive saved review')).toBeVisible();
    await page.evaluate(mode=>{
      if(mode==='newer-denial') window.receive(false);
      window.reply(mode!=='denied');
    },scenario);
    await page.waitForTimeout(150);
    if(scenario==='approved'){
      await expect(page.getByLabel('Inactive saved review')).toHaveCount(0);
      await approve.click();
      const calls=await page.evaluate(()=>window.sent);
      assert.equal(calls.length,1);
      assert.equal(calls[0].id,'plan-1');
      assert.equal(calls[0].response.review_id,'review-1');
      assert.equal(calls[0].response.action,'approve');
    }else{
      await expect(page.getByLabel('Inactive saved review')).toBeVisible();
      assert.equal(await approve.evaluate(button=>Boolean(button.closest('[inert]'))),true);
      await approve.click({force:true});
      assert.deepEqual(await page.evaluate(()=>window.sent),[]);
    }
    assert.deepEqual(errors,[]);
    await page.close();
  }
});
