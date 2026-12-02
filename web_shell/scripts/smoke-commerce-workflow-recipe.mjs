/** Loopback-only browser qualification. The Python harness reports all substituted boundaries. */
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';
import {chromium, expect} from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
const option = name => args[args.indexOf(name) + 1];
assert(args.includes('--base-url') && args.includes('--evidence-dir'), '--base-url and --evidence-dir required');
const backend = new URL(option('--base-url'));
assert(['127.0.0.1', 'localhost', '[::1]'].includes(backend.hostname), 'Only loopback fixture hosts are allowed');
assert(backend.protocol==='http:' && !backend.username && !backend.password && backend.pathname==='/' && !backend.search && !backend.hash, 'Use a credential-free HTTP loopback origin');
const root = path.resolve(args.includes('--source-root') ? option('--source-root') : path.dirname(shell));
const evidenceDir = path.resolve(option('--evidence-dir'));
await fs.mkdir(evidenceDir, {recursive: false});
const entry = `
import React, {useState} from 'react';
import {createRoot} from 'react-dom/client';
import {BrowserRouter} from 'react-router-dom';
import ApprovalCard from ${JSON.stringify(path.join(root, 'chat-ui/src/core/ui/ApprovalCard.js'))};
import {PageRenderer} from ${JSON.stringify(path.join(root, 'chat-ui/src/ui/page-renderer/index.js'))};
import WorkflowPlanReview from ${JSON.stringify(path.join(root, 'factory_app/workflows/AgentGenerator/ui/WorkflowPlanReview.jsx'))};
import {ChatUIProvider} from ${JSON.stringify(path.join(root, 'chat-ui/src/context/ChatUIContext.jsx'))};
import {openAuthenticatedWebSocket} from ${JSON.stringify(path.join(root, 'chat-ui/src/adapters/websocketAuth.js'))};
const config = await fetch('/fixture/config').then(r => r.json());
localStorage.setItem('access_token', config.token);
const auth = {getAccessToken: () => config.token, getCurrentUser: async () => ({id: config.user_id, app_id: config.app_id})};
window.fixtureSockets = [];
window.connectWorkflow = payload => {
  const target = new URL(payload.websocket_url, ${JSON.stringify(backend.origin)});
  target.protocol = target.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = openAuthenticatedWebSocket(target.href, config.token);
  window.fixtureSockets.push(socket);
  return new Promise((resolve, reject) => {socket.onopen = () => resolve(true); socket.onerror = () => reject(Error('fixture socket failed'));});
};
function Fixture() {
 const [current, setCurrent] = useState(config); const [error, setError] = useState('');
 async function post(url, payload = {}) {
  const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json', Authorization:'Bearer '+config.token}, body:JSON.stringify(payload)});
  const value = await r.json(); if (!r.ok) throw Error(JSON.stringify(value)); return value;
 }
 return <main style={{maxWidth:1100,margin:'auto',padding:20,fontFamily:'Arial'}}>
  <h1>Commerce workflow qualification</h1>
  <p>Isolated fixture app. Generation and execution substitutions are recorded in the evidence.</p>
  {error && <p role="alert">{error}</p>}
  {!current.generated && !current.review && <button onClick={async () => {
    try {const review = await post('/fixture/select'); setCurrent({...current, review:review.review || review});} catch(e) {setError(e.message);}
  }}>Review commerce recipe</button>}
  {!current.generated && current.review && React.createElement(current.review.workflow_count === undefined ? ApprovalCard : WorkflowPlanReview, {payload:current.review, workflowName:current.review.workflow_count === undefined ? 'DesignDocs' : 'AgentGenerator', onResponse:async response => {
    try {await post('/fixture/approve', response); setCurrent(await fetch('/fixture/config').then(r=>r.json()));} catch(e) {setError(e.message);}
  }})}
  {current.generated && <>
    <nav aria-label="Generated app pages"><button onClick={()=>setCurrent({...current, selectedPage:'operations'})}>Operations</button><button onClick={()=>setCurrent({...current, selectedPage:'products'})}>Products</button><button onClick={()=>setCurrent({...current, selectedPage:'orders'})}>Orders</button></nav>
    <PageRenderer schema={current.pages[current.selectedPage || 'operations']} />
  </>}
 </main>;
}
createRoot(document.getElementById('root')).render(<BrowserRouter><ChatUIProvider authAdapter={auth} uiConfig={{appId:config.app_id,chat:{defaultAppId:config.app_id}}}><Fixture/></ChatUIProvider></BrowserRouter>);
`;
const styles=await postcss([tailwindcss()]).process((await fs.readFile(path.join(shell,'styles.css'),'utf8'))+'\n@source '+JSON.stringify(path.join(root,'chat-ui/src/ui'))+';', {from:path.join(shell,'styles.css')});
const mermaidScript=process.env.MOZAIKS_MERMAID_SCRIPT ? await fs.readFile(process.env.MOZAIKS_MERMAID_SCRIPT) : null;
const compiled = await build({stdin:{contents:entry,resolveDir:shell,loader:'jsx'},bundle:true,write:false,format:'esm',
  jsx:'automatic',loader:{'.js':'jsx','.png':'dataurl'},nodePaths:[path.join(shell,'node_modules')],
  alias:{react:path.join(shell,'node_modules/react'),'react-dom':path.join(shell,'node_modules/react-dom'),'react-router-dom':path.join(shell,'node_modules/react-router-dom')},
  plugins:[{name:'public-review-exports',setup(builder){builder.onResolve({filter:/^@mozaiks\/chat-ui$/},()=>({path:'review-exports',namespace:'public-review'}));builder.onLoad({filter:/.*/,namespace:'public-review'},()=>({contents:'export {default as ApprovalCard} from '+JSON.stringify(path.join(root,'chat-ui/src/core/ui/ApprovalCard.js'))+'; export {default as DiagramViewer} from '+JSON.stringify(path.join(root,'chat-ui/src/core/ui/DiagramViewer.js'))+';',resolveDir:root}));}}],
  define:{'process.env.NODE_ENV':'"test"','process.env':'{}'}});
await fs.writeFile(path.join(evidenceDir, 'app.js'), compiled.outputFiles[0].text);
const html = '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/app.css"></head><body><div id="root"></div>'+(mermaidScript?'<script src="/mermaid.js"></script>':'')+'<script type="module" src="/app.js"></script></body></html>';
const proxy = http.createServer(async (request,response) => {
 try {
  if (request.url==='/app.css') {response.setHeader('Content-Type','text/css');response.end(styles.css);return;}
  if (request.url==='/mermaid.js' && mermaidScript) {response.setHeader('Content-Type','text/javascript');response.end(mermaidScript);return;}
  if (request.url.startsWith('/fixture/') || request.url.startsWith('/api/')) {
   const target = new URL(request.url, backend);
   const headers = {...request.headers}; delete headers.host;
   let body = ''; for await (const chunk of request) body += chunk;
   const result = await fetch(target,{method:request.method,headers,...(body?{body}:{})});
   response.writeHead(result.status,{'Content-Type':result.headers.get('content-type') || 'application/json'});
   response.end(Buffer.from(await result.arrayBuffer())); return;
  }
  response.setHeader('Content-Type',request.url==='/app.js'?'text/javascript':'text/html');
  response.end(request.url==='/app.js'?compiled.outputFiles[0].text:html);
 } catch(error) {response.statusCode=502; response.end(JSON.stringify({error:error.message}));}
});
await new Promise(resolve => proxy.listen(0,'127.0.0.1',resolve));
let browser;
try {
 browser = await chromium.launch({headless:true, ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH ? {executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH} : {})});
 const page = await browser.newPage({viewport:{width:1440,height:1000}});
 const errors=[]; page.on('pageerror',error => errors.push(error.message));
 await page.goto(`http://127.0.0.1:${proxy.address().port}`);
 await page.getByRole('button',{name:'Review commerce recipe',exact:true}).click();
 await expect(page.getByRole('button',{name:'Approve permissions',exact:true})).toBeVisible();
 await expect(page.getByText(/Selected pack commerce version/)).toBeVisible();
 await page.screenshot({path:path.join(evidenceDir,'recipe-review.png'),fullPage:true});
 const approvalResponse=page.waitForResponse(response=>response.url().endsWith('/fixture/approve') && response.request().method()==='POST');
 await page.getByRole('button',{name:'Approve permissions',exact:true}).click();
 const approved=await approvalResponse; assert.equal(approved.status(),200,await approved.text());
 await expect(page.getByRole('button',{name:'Approve workflow plan',exact:true})).toBeVisible();
 await page.screenshot({path:path.join(evidenceDir,'workflow-plan-review.png'),fullPage:true});
 const planResponse=page.waitForResponse(response=>response.url().endsWith('/fixture/approve') && response.request().method()==='POST');
 await page.getByRole('button',{name:'Approve workflow plan',exact:true}).click();
 const planApproved=await planResponse; assert.equal(planApproved.status(),200,await planApproved.text());
 await expect(page.getByRole('navigation',{name:'Generated app pages'})).toBeVisible({timeout:60000});
 const config=await page.evaluate(()=>fetch('/fixture/config').then(r=>r.json()));
 const unauthorized=await page.evaluate(()=>fetch('/api/workflows').then(r=>r.status));
 assert.equal(unauthorized,401,'Unauthenticated workflow access must fail');
 const launches=[];
 for (const [workflow,label] of [['ListingReview','Review listing'],['PaidOrderReview','Review paid order']]) {
  const responsePromise=page.waitForResponse(r=>r.url().endsWith('/api/workflows/trigger') && r.request().method()==='POST');
  await page.getByRole('button',{name:label,exact:true}).click();
  const response=await responsePromise;
  assert.equal(response.status(),200,await response.text());
  const launch=await response.json(); launches.push(launch);
  assert.equal(launch.requested_workflow_id || launch.workflow_id,workflow);
  await page.evaluate(payload=>window.connectWorkflow(payload),launch);
 }
 await expect.poll(async()=>{
  const r=await page.evaluate(()=>fetch('/fixture/evidence').then(r=>r.json()));
  if(r.results?.some(row=>row.status==='failed')) throw Error(JSON.stringify(r.results));
  return r.results?.filter(row=>row.status==='completed').length || 0;
 },{timeout:60000}).toBeGreaterThanOrEqual(3);
 const before=await page.evaluate(()=>fetch('/fixture/evidence').then(r=>r.json()));
 assert.equal(before.results.length,3);
 assert.equal(before.model_calls.length,5,'The two loaders and three result stages must execute through native AG2');
 assert(before.model_calls.every(call=>call.fixture===true && call.actual_prompt_projection_confirmed===true));
 assert(before.results.every(row=>row.execution==='native_ag2_loopback_model_fixture'));
 assert(before.results.every(row=>row.status==='completed'),JSON.stringify(before.results));
 const consumer=before.results.find(row=>row.workflow==='Fulfillment');
 const producer=before.results.find(row=>row.workflow==='PaidOrderReview');
 assert.equal(consumer.workflow_inputs.schema_version,'mozaiks.workflow_inputs.v1');
 assert.equal(consumer.workflow_inputs.consumer_workflow,'Fulfillment');
 const pinned=consumer.workflow_inputs.inputs.paid_order;
 assert.equal(pinned.workflow,'PaidOrderReview');
 assert.equal(pinned.source_chat_id,producer.chat_id);
 assert.equal(pinned.context_key,'fulfillment_request');
 assert.equal(pinned.kind,'context');
 assert.equal(pinned.value.schema_version,'commerce.fulfillment_request.v1');
 assert.deepEqual(pinned.value,producer.output.request);
 const canonical=Object.fromEntries(Object.keys(pinned.value).sort().map(key=>[key,pinned.value[key]]));
 assert.equal(pinned.sha256,createHash('sha256').update(JSON.stringify(canonical)).digest('hex'));
 const persistedConsumer=before.sessions.find(row=>row._id===consumer.chat_id);
 const persistedProducer=before.sessions.find(row=>row._id===producer.chat_id);
 assert.deepEqual(persistedConsumer.workflow_inputs,consumer.workflow_inputs);
 assert.deepEqual(persistedProducer.fulfillment_request,pinned.value);
 assert.equal(before.session_state.journey_registry_digest,before.registry_digest);
 assert.equal(before.raw_router_state.journey_registry_digest,before.registry_digest);
 assert.equal(typeof before.registry_digest,'string');
 assert(before.registry_digest.length>20);
 assert.equal(persistedConsumer.journey_instance_id,persistedProducer.journey_instance_id);
 assert.equal(consumer.workflow_inputs.journey_instance_id,persistedProducer.journey_instance_id);
 assert.equal(before.session_state.journey_instance_id,persistedProducer.journey_instance_id);
 assert.equal(before.raw_router_state.journey_instance_id,persistedProducer.journey_instance_id);
 const appRecord=before.build_records.find(row=>row._id===before.app_build_record_id);
 const workflowRecord=before.build_records.find(row=>row._id===before.workflow_build_record_id);
 assert(appRecord && workflowRecord,'Canonical archive writers must persist both build records');
 assert.equal(appRecord.canonical_inputs_version.workflow_bundle,workflowRecord._id);
 assert(workflowRecord.canonical_inputs_version.design_docs,'Workflow archive must pin the saved design');
 assert.equal(before.workflow_quality_gate.passed,true);
 assert.equal(before.workflow_integration_validation.passed,true);
 const canonicalRecords=await page.evaluate(async()=>{
   const config=await fetch('/fixture/config').then(r=>r.json());
   const call=async(action,params)=>fetch('/api/modules/commerce/'+action,{method:'POST',headers:{'Content-Type':'application/json',Authorization:'Bearer '+config.token},body:JSON.stringify({params})}).then(r=>r.json());
   return {product:await call('get_product',{product_id:config.fixture_records.product_id}),order:await call('get_order',{order_id:config.fixture_records.order_id})};
 });
 assert.equal(canonicalRecords.product.product.status,config.variant==='standard'?'active':'draft');
 assert.equal(canonicalRecords.order.order.status,config.variant==='standard'?'fulfilled':'paid');
 const negative=await page.evaluate(async()=>{
   const config=await fetch('/fixture/config').then(r=>r.json());
   const post=(url,body,token=config.token)=>fetch(url,{method:'POST',headers:{'Content-Type':'application/json',Authorization:'Bearer '+token},body:JSON.stringify(body)}).then(r=>r.status);
   return {foreign:await post('/api/workflows/trigger',{workflow_id:'ListingReview',app_id:'foreign-app'}),internal:await post('/api/modules/commerce/record_checkout_result',{params:{}}),readonly:await post('/api/modules/commerce/update_order_status',{params:{order_id:config.fixture_records.order_id,status:'fulfilled'}},config.readonly_token)};
 });
 assert.equal(negative.foreign,403); assert.equal(negative.internal,404); assert.equal(negative.readonly,403);
 const event=before.events.find(row=>row.type==='domain.commerce.order.paid');
 assert(event?.id,'A real Commerce paid event must have been emitted');
 const duplicateEvent=await page.evaluate(id=>fetch('/fixture/replay',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({event_id:id})}).then(r=>r.json()),event.id);
 assert.equal(duplicateEvent.triggers.at(-1).status,'replay_suppressed');
 const replay=await page.evaluate(()=>fetch('/fixture/replay',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).then(r=>r.json()));
 const after=await page.evaluate(()=>fetch('/fixture/evidence').then(r=>r.json()));
 assert.equal(after.results.length,before.results.length,'Duplicate completion must not create another consumer');
 const dependencyEdges=(after.graph?.edges || config.graph?.edges || []).filter(e=>(e.metadata?.relationship || e.relationship)==='workflow_dependency');
 assert.equal(dependencyEdges.length,1,'Only the paid-order review is a fulfillment prerequisite');
 const dependencyNodes=after.graph?.nodes || config.graph?.nodes || [];
 const dependencyText=JSON.stringify({edge:dependencyEdges[0],nodes:dependencyNodes.filter(n=>[dependencyEdges[0].source_node_id,dependencyEdges[0].target_node_id].includes(n.node_id))});
 assert.match(dependencyText,/PaidOrderReview/);
 assert.match(dependencyText,/Fulfillment/);
 assert.match(JSON.stringify(dependencyEdges[0]),/paid_order/);
 assert.match(JSON.stringify(dependencyEdges[0]),/registry_checksum/);
 assert(dependencyEdges[0].source_ref_id);
 assert(dependencyEdges[0].artifact_version_id);
 assert.equal(errors.length,0,JSON.stringify(errors));
 const navigation=page.getByRole('navigation',{name:'Generated app pages'});
 await navigation.getByRole('button',{name:'Products',exact:true}).click();
 await expect(page.getByRole('table').getByText('Synthetic canvas bag',{exact:true})).toBeVisible();
 await page.screenshot({path:path.join(evidenceDir,'commerce-products.png'),fullPage:true});
 await navigation.getByRole('button',{name:'Orders',exact:true}).click();
 await expect(page.getByRole('table').getByText(config.fixture_records.order_id,{exact:true})).toBeVisible();
 await page.screenshot({path:path.join(evidenceDir,'commerce-orders.png'),fullPage:true});
 await navigation.getByRole('button',{name:'Operations',exact:true}).click();
 await page.screenshot({path:path.join(evidenceDir,'commerce-operations.png'),fullPage:true});
 const evidence={scope:'Built existing review/page components; real loopback HTTP and browser WebSockets; execution substitutions are declared by the Python harness',launches,replay,duplicateEvent,canonicalRecords,negative,...after};
 delete evidence.token;
 await fs.writeFile(path.join(evidenceDir,'browser.json'),JSON.stringify(evidence,null,2));
 console.log(JSON.stringify({success:true,variant:config.variant,results:after.results.length,dependencyEdges:dependencyEdges.length,limitations:after.limitations || config.limitations || []}));
 await page.evaluate(()=>window.fixtureSockets.forEach(socket=>socket.close()));
} finally {
 if(browser) await browser.close();
 await new Promise(resolve=>proxy.close(resolve));
}
