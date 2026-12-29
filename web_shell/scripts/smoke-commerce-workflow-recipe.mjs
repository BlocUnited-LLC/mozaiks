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
const details = args.includes('--generated-app');
if (details) assert(option('--generated-app') && !option('--generated-app').startsWith('--'), '--generated-app requires the generated app directory');
const backend = new URL(option('--base-url'));
assert(['127.0.0.1', 'localhost', '[::1]'].includes(backend.hostname), 'Only loopback fixture hosts are allowed');
assert(backend.protocol==='http:' && !backend.username && !backend.password && backend.pathname==='/' && !backend.search && !backend.hash, 'Use a credential-free HTTP loopback origin');
const root = path.resolve(args.includes('--source-root') ? option('--source-root') : path.dirname(shell));
const evidenceDir = path.resolve(option('--evidence-dir'));
await fs.mkdir(evidenceDir, {recursive: false});
const entry = appDir => `
import React, {useState} from 'react';
import {createRoot} from 'react-dom/client';
import {BrowserRouter,useLocation} from 'react-router-dom';
import ApprovalCard from ${JSON.stringify(path.join(root, 'chat-ui/src/core/ui/ApprovalCard.js'))};
import {PageRenderer} from ${JSON.stringify(path.join(root, 'chat-ui/src/ui/page-renderer/index.js'))};
import WorkflowPlanReview from ${JSON.stringify(path.join(root, 'factory_app/workflows/AgentGenerator/ui/WorkflowPlanReview.jsx'))};
import {ChatUIProvider} from ${JSON.stringify(path.join(root, 'chat-ui/src/context/ChatUIContext.jsx'))};
import {openAuthenticatedWebSocket} from ${JSON.stringify(path.join(root, 'chat-ui/src/adapters/websocketAuth.js'))};
${appDir ? `
import {register} from ${JSON.stringify(path.join(appDir,'ui/index.js'))};
import {registerComponent} from ${JSON.stringify(path.join(root,'chat-ui/src/registry/componentRegistry.js'))};
import RouteRenderer from ${JSON.stringify(path.join(root,'chat-ui/src/components/RouteRenderer.jsx'))};
import NavigationProvider from ${JSON.stringify(path.join(root,'chat-ui/src/providers/NavigationProvider.jsx'))};
register(registerComponent);` : ''}
const config = await fetch('/fixture/config').then(r => r.json());
localStorage.setItem('access_token', config.token);
const auth = {getAccessToken: () => config.token, getCurrentUser: async () => ({id: config.user_id, app_id: config.app_id})};
window.mozaiksAuth = auth;
window.fixtureSockets = [];
window.connectWorkflow = payload => {
  const target = new URL(payload.websocket_url, ${JSON.stringify(backend.origin)});
  target.protocol = target.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = openAuthenticatedWebSocket(target.href, config.token);
  window.fixtureSockets.push(socket);
  return new Promise((resolve, reject) => {socket.onopen = () => resolve(true); socket.onerror = () => reject(Error('fixture socket failed'));});
};
function Fixture() {
 const {pathname}=useLocation();
 const [current, setCurrent] = useState(config); const [error, setError] = useState('');
 async function post(url, payload = {}) {
  const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json', Authorization:'Bearer '+config.token}, body:JSON.stringify(payload)});
  const value = await r.json(); if (!r.ok) throw Error(JSON.stringify(value)); return value;
 }
 if (config.customer) {
  const schema = config.pages[pathname.slice(1)];
  ${appDir ? `if (!schema) return <NavigationProvider config={{pages:config.routes,landing_spot:'/orders'}}>
   <RouteRenderer isAuthenticated={true}/>
  </NavigationProvider>;` : ''}
  return <PageRenderer key={pathname} schema={schema}/>;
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
const compile = appDir => build({stdin:{contents:entry(appDir),resolveDir:shell,loader:'jsx'},bundle:true,write:false,format:'esm',outfile:'app.js',
  jsx:'automatic',loader:{'.js':'jsx','.png':'dataurl'},nodePaths:[path.join(shell,'node_modules')],
  alias:{'@mozaiks/chat-ui/ui':path.join(root,'chat-ui/src/ui/index.js'),react:path.join(shell,'node_modules/react'),'react-dom':path.join(shell,'node_modules/react-dom'),'react-router-dom':path.join(shell,'node_modules/react-router-dom')},
  plugins:[{name:'public-review-exports',setup(builder){builder.onResolve({filter:/^@mozaiks\/chat-ui$/},()=>({path:'review-exports',namespace:'public-review'}));builder.onLoad({filter:/.*/,namespace:'public-review'},()=>({contents:'export {default as ApprovalCard} from '+JSON.stringify(path.join(root,'chat-ui/src/core/ui/ApprovalCard.js'))+'; export {default as DiagramViewer} from '+JSON.stringify(path.join(root,'chat-ui/src/core/ui/DiagramViewer.js'))+';',resolveDir:root}));}}],
  define:{'process.env.NODE_ENV':'"test"','process.env':'{}'}});
let compiled = await compile();
await fs.writeFile(path.join(evidenceDir, 'app.js'), compiled.outputFiles[0].text);
const html = '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/app.css"></head><body><div id="root"></div>'+(mermaidScript?'<script src="/mermaid.js"></script>':'')+'<script type="module" src="/app.js"></script></body></html>';
const proxy = http.createServer(async (request,response) => {
 try {
  if (request.url==='/app.css') {response.setHeader('Content-Type','text/css');response.end(styles.css+(compiled.outputFiles.find(f=>f.path.endsWith('.css'))?.text || ''));return;}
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
function verifyHandoff(before,producer,consumer) {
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
 return pinned.value;
}

async function post(view, url, params={}, status=200) {
 const response = await view.evaluate(async ({url,params})=>{
  const res = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json',
   Authorization:'Bearer '+localStorage.getItem('access_token')},
   body:JSON.stringify(url.startsWith('/api/modules/') ? {params} : params)});
  return {status:res.status, data:res.ok ? await res.json() : null};
 },{url,params});
 assert.equal(response.status,status,url);
 return response.data;
}
const action=(view,name,params,status)=>post(view,'/api/modules/commerce/'+name,params,status);

async function clickCommerce(view,label,name) {
 const pending=view.waitForResponse(r=>new URL(r.url()).pathname==='/api/modules/commerce/'+name && r.request().method()==='POST');
 await view.getByRole('button',{name:label,exact:true}).click();
 const response=await pending;
 assert.equal(response.status(),200,name);
 return response.json();
}

async function checkOrders(buyers, config, expected) {
 for (const [i,{view,order}] of buyers.entries()) {
  const peer=buyers[1-i].order.order_id;
  if (expected[i]==='checkout_pending') await view.goto(new URL('/orders',view.url()).href);
  else await view.reload();
  const table=view.getByRole('table');
  await expect(table.getByText(order.order_id,{exact:true})).toBeVisible();
  const row=table.getByRole('row').filter({hasText:order.order_id});
  await expect(row.getByText(new RegExp('^'+expected[i].replace('_','[ _]')+'$','i'))).toBeVisible();
  await expect(table.getByText(peer,{exact:true})).toHaveCount(0);
  await expect(table.getByText(config.fixture_records.order_id,{exact:true})).toHaveCount(0);
  const listed=await action(view,'list_orders');
  assert.deepEqual(listed.orders.map(o=>o.order_id),[order.order_id]);
  const own=await action(view,'get_order',{order_id:order.order_id});
  assert.equal(own.order.status,expected[i]);
  assert.equal(own.order.actor_id,order.actor_id);
  assert.equal(own.order.total_amount,order.total_amount);
  assert.equal(own.order.fulfillment.status,expected[i]==='fulfilled'?'fulfilled':'not_started');
  assert.deepEqual(await action(view,'get_order',{order_id:peer}),{order:null,error:'order not found'});
  for (const order_id of [peer,order.order_id]) {
   await action(view,'update_order_status',{order_id,status:'fulfilled'},403);
  }
 }
}

async function checkDetails(buyers) {
 const evidence=[];
 for (const [i,{view,order,title}] of buyers.entries()) {
  const peer=buyers[1-i].order;
  const summary=response=>new URL(response.url()).pathname==='/api/modules/commerce/get_order_summary';
  const route='/orders/'+order.order_id;
  const verifyOwn=async()=>{
   await expect(view.getByRole('heading',{name:'Order details'})).toBeVisible();
   await expect(view.getByText(title,{exact:true})).toBeVisible();
   await expect(view.getByText(order.total_display,{exact:true})).toBeVisible();
   assert.equal(new URL(view.url()).pathname,route);
   await expect(view.getByText(order.order_id,{exact:false})).toHaveCount(0);
  };
  await view.getByRole('table').getByText(order.order_id,{exact:true}).click();
  const guard=view.waitForResponse(summary);
  await view.getByRole('button',{name:'View Order',exact:true}).click();
  const response=await guard;
  assert.equal(response.status(),200);
  assert.deepEqual(await response.json(),{
   allowed:true,items:[{title,quantity:1}],status:i===0?'fulfilled':'paid',
   fulfillment:i===0?'fulfilled':'not_started',total_display:order.total_display,
  });
  await verifyOwn();
  const desktop=view.viewportSize();
  if(i===1) await view.setViewportSize({width:390,height:844});
  await view.reload();
  await verifyOwn();
  assert(await view.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  const reloadWidth=view.viewportSize().width;
  if(i===1) await view.setViewportSize(desktop);
  await view.getByRole('link',{name:'Back to Orders'}).click();
  await expect(view.getByRole('table').getByText(order.order_id,{exact:true})).toBeVisible();
  const foreign=view.waitForResponse(summary);
  await view.goto(new URL('/orders/'+peer.order_id,view.url()).href);
  const denied=await foreign;
  assert.equal(denied.status(),200);
  assert.deepEqual(await denied.json(),{allowed:false});
  await expect(view.getByRole('heading',{name:'Access denied'})).toBeVisible();
  for (const value of [peer.order_id,peer.actor_id,peer.total_display,buyers[1-i].title]) {
   await expect(view.getByText(value,{exact:false})).toHaveCount(0);
  }
  evidence.push({opened:true,reloaded:true,reloadWidth,foreignDenied:true});
 }
 return evidence;
}

async function checkRefinement(merchant,config,reviewAction) {
 // Only load UI from an explicit local fixture directory matching the just-verified app archive.
 if(details) {
  const appDir=path.resolve(option('--generated-app'));
  const hashes=config.app_archive_closure.file_sha256;
  for(const file of ['ui/index.js','ui/route_manifest.json','ui/lib/moduleApi.js','ui/pages/custom/orderid.jsx']) {
   const digest=createHash('sha256').update(await fs.readFile(path.join(appDir,file))).digest('hex');
   assert.equal(digest,hashes[file],file);
  }
  compiled=await compile(appDir);
 }
 const readonly=await merchant.evaluate(async()=>{
  const config=await fetch('/fixture/config').then(r=>r.json());
  return (await fetch('/fixture/refine/customers',{method:'POST',headers:{Authorization:'Bearer '+config.readonly_token}})).status;
 });
 assert.equal(readonly,403);
 const credentials=await post(merchant,'/fixture/refine/customers');
 const product=(await action(merchant,'create_product',{title:'Synthetic pencil set',price_amount:10,
  track_inventory:true,inventory_quantity:5,currency:'USD',status:'active'})).product;
 const products=[product.product_id,config.fixture_records.sellable_id];
 const buyers=[];
 const errors=[];
 // Only bootstrap is substituted. Orders, cart and checkout always use the generated module's HTTP routes.
 for (const [i,[actor,token]] of Object.entries(credentials).entries()) {
  const view=await browser.newPage({viewport:{width:1360,height:960}});
  view.on('pageerror',()=>errors.push('Customer page error'));
  await view.route('**/fixture/**',r=>{
   const path=new URL(r.request().url()).pathname;
   if(path==='/fixture/refine/apply') return r.continue();
   if(path!=='/fixture/config') return r.abort();
   const {products,cart,orders}=config.pages;
   return r.fulfill({json:{app_id:config.app_id,user_id:actor,token,customer:true,routes:config.custom_routes,pages:{products,cart,orders}}});
  });
  await view.goto(new URL('/products',merchant.url()).href);
  const title=i===0?product.title:'Synthetic notebook';
  await view.getByRole('table').getByText(title,{exact:true}).click();
  assert.equal((await clickCommerce(view,'Add to Cart','add_cart_item')).success,true);
  await view.getByRole('button',{name:'View Cart',exact:true}).click();
  await expect(view.getByRole('table').getByText(title,{exact:true})).toBeVisible();
  assert.equal((await action(view,'get_cart')).cart.actor_id,actor);
  const {order}=await clickCommerce(view,'Checkout','start_checkout');
  assert.equal(order.actor_id,actor);
  assert.equal(order.total_amount,1000+i);
  await action(view,'create_product',{title:'Denied',price_amount:10},403);
  await action(view,'record_checkout_result',{order_id:order.order_id},404);
  await post(view,'/fixture/refine/apply',{},403);
  buyers.push({view,order,title});
 }
 assert.equal(buyers.length,2);
 await checkOrders(buyers,config,['checkout_pending','checkout_pending']);
 const revision=await post(merchant,'/fixture/refine/apply');
 assert.equal(revision.parent,config.workflow_build_record_id);
 assert.notEqual(revision.child,revision.parent);
 const outcomes=[];
 for (const [i,{order}] of buyers.entries()) {
  // Use the same page action as the original, with a fresh order and page-event identity.
  const launch=await post(merchant,'/api/workflows/trigger',{...reviewAction,
   context_variables:{order_id:order.order_id,trigger_event_id:'page-order-'+order.order_id}});
  await merchant.evaluate(payload=>window.connectWorkflow(payload),launch);
  const evidence=()=>merchant.evaluate(()=>fetch('/fixture/evidence').then(r=>r.json()));
  await expect.poll(async()=>{
   const {results}=await evidence();
   if(results.some(row=>row.status==='failed')) throw Error('Revised order workflow failed');
   return results.filter(row=>row.settled).length;
  },{timeout:30000}).toEqual(5+i*2);
  const state=await evidence();
  const journeys=state.results.filter(row=>row.workflow==='Fulfillment').map(row=>row.workflow_inputs.journey_instance_id);
  assert.equal(new Set(journeys).size,i+2);
  const [producer,consumer]=state.results.slice(-2);
  assert.equal(producer.workflow,'PaidOrderReview');
  assert.equal(consumer.workflow,'Fulfillment');
  const input=verifyHandoff(state,producer,consumer);
  assert.equal(launch.chat_id,producer.chat_id);
  assert.equal(input.order_id,order.order_id);
  assert.equal(input.source_event_id,'page-order-'+order.order_id);
  assert.equal(input.total_amount,order.total_amount);
  assert.equal(input.decision,i===0?'approve':'review_required');
  assert.equal(consumer.output.outcome,i===0?'fulfilled':'review_required');
  outcomes.push({amount:input.total_amount,decision:input.decision,outcome:consumer.output.outcome});
  assert.equal(state.model_calls.length,8+3*i);
  assert(state.model_calls.every(c=>c.fixture && c.actual_prompt_projection_confirmed));
  assert.deepEqual(state.model_calls.filter(c=>c.limit!==undefined).map(c=>c.limit),
   [10000,10000,...Array(2+i*2).fill(1000)]);
 }
 const replay=await post(merchant,'/fixture/refine/replay');
 await checkOrders(buyers,config,['fulfilled','paid']);
 const all=await action(merchant,'list_orders');
 assert.deepEqual(all.orders.map(o=>o.order_id).sort(),
  [config.fixture_records.order_id,...buyers.map(b=>b.order.order_id)].sort());
 const inventory=[];
 for (const product_id of products) {
  const {product}=await action(merchant,'get_product',{product_id});
  inventory.push(product.inventory_quantity);
 }
 assert.deepEqual(inventory,[4,3]);
 const orderDetails=details ? await checkDetails(buyers) : undefined;
 assert.deepEqual(errors,[]);
 for(const {view} of buyers) await view.context().close();
 return {revision,outcomes,replay,inventory,orderDetails};
}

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
 if(details) {
  assert(config.refine, '--generated-app requires a --refine server');
  const anonymous=await page.evaluate(()=>fetch('/api/modules/commerce/get_order_summary',{
   method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({order_id:'unavailable'}),
  }).then(r=>r.status));
  assert.equal(anonymous,401);
 }
 const unauthorized=await page.evaluate(()=>fetch('/api/workflows').then(r=>r.status));
 assert.equal(unauthorized,401,'Unauthenticated workflow access must fail');
 const launches=[];
 let reviewAction;
 for (const [workflow,label] of [['ListingReview','Review listing'],['PaidOrderReview','Review paid order']]) {
  const responsePromise=page.waitForResponse(r=>r.url().endsWith('/api/workflows/trigger') && r.request().method()==='POST');
  await page.getByRole('button',{name:label,exact:true}).click();
  const response=await responsePromise;
  assert.equal(response.status(),200,await response.text());
  if(config.refine && workflow==='PaidOrderReview') reviewAction=response.request().postDataJSON();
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
 verifyHandoff(before,producer,consumer);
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
 let after=await page.evaluate(()=>fetch('/fixture/evidence').then(r=>r.json()));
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
 const navigation=page.getByRole('navigation',{name:'Generated app pages'});
 await navigation.getByRole('button',{name:'Products',exact:true}).click();
 await expect(page.getByRole('table').getByText('Synthetic canvas bag',{exact:true})).toBeVisible();
 await page.screenshot({path:path.join(evidenceDir,'commerce-products.png'),fullPage:true});
 await navigation.getByRole('button',{name:'Orders',exact:true}).click();
 await expect(page.getByRole('table').getByText(config.fixture_records.order_id,{exact:true})).toBeVisible();
 await page.screenshot({path:path.join(evidenceDir,'commerce-orders.png'),fullPage:true});
 await navigation.getByRole('button',{name:'Operations',exact:true}).click();
 await page.screenshot({path:path.join(evidenceDir,'commerce-operations.png'),fullPage:true});
 const refinement=config.refine ? await checkRefinement(page,config,reviewAction) : undefined;
 if(refinement) after=await page.evaluate(()=>fetch('/fixture/evidence').then(r=>r.json()));
 assert.equal(errors.length,0,JSON.stringify(errors));
 const evidence={refinement,scope:'Built existing review/page components; real loopback HTTP and browser WebSockets; execution substitutions are declared by the Python harness',launches,replay,duplicateEvent,canonicalRecords,negative,...after};
 delete evidence.token;
 await fs.writeFile(path.join(evidenceDir,'browser.json'),JSON.stringify(evidence,null,2));
 console.log(JSON.stringify({success:true,variant:config.variant,results:after.results.length,dependencyEdges:dependencyEdges.length,limitations:after.limitations || config.limitations || []}));
 await page.evaluate(()=>window.fixtureSockets.forEach(socket=>socket.close()));
} finally {
 if(browser) await browser.close();
 await new Promise(resolve=>proxy.close(resolve));
}
