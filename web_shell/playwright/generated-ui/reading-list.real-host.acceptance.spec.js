// Source patterns: verified reader-v2.mjs fcc57fe5 and current paired real-host acceptance.
// Real Keycloak/PKCE + real HTTP/Mongo; no routed module responses or injected auth session.
import {readFileSync,writeFileSync,renameSync} from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {expect,test} from '@playwright/test';
import {loopbackBaseUrl,realHostSettings,routeInventory} from '../fixtures/generatedUiRealHost.js';
import {createReadingListNetworkGuard} from '../fixtures/readingListNetworkGuard.js';
const shell=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../..');
const {profile,runId,baseURL}=realHostSettings(shell);
const environment=JSON.parse(readFileSync(process.env.COMMUNITY_LIVE_CONFIG,'utf8'));
if(loopbackBaseUrl(environment.base_url)!==baseURL) throw Error('Wrong owned identity environment');
const apiURL=loopbackBaseUrl(environment.api_url), issuer=new URL(environment.auth_issuer);
loopbackBaseUrl(issuer.origin);
if(profile.routes.filter(r=>!r.excluded_reason).map(r=>r.path).join(',')!=='/books') throw Error('Unexpected route inventory');

async function signIn(page,username,onReady=()=>{}){
 const identity=environment.users.find(u=>u.username===username);
 expect(identity,'Synthetic account must exist').toBeTruthy();
 await page.goto(baseURL+'/books');
 const signInButton=page.getByRole('button',{name:'Sign in',exact:true});
 await expect(signInButton).toBeVisible(); onReady();
 await signInButton.click();
 await expect(page).toHaveURL(url=>url.origin===issuer.origin&&url.pathname===issuer.pathname+'/protocol/openid-connect/auth');
 await page.locator('#username').fill(username); await page.locator('#password').fill(identity.password);
 const exchange=page.waitForResponse(r=>r.url()===issuer.href+'/protocol/openid-connect/token'&&r.request().method()==='POST');
 const [response]=await Promise.all([exchange,page.locator('#kc-login').click()]);
 expect(response.status()).toBe(200);
 await expect(page).toHaveURL(baseURL+'/books');
 await expect.poll(()=>page.evaluate(async()=> (await window.mozaiksAuth?.getCurrentUser())?.id)).toEqual(expect.any(String));
 return page.evaluate(async()=> (await window.mozaiksAuth.getCurrentUser()).id);
}
async function invoke(page,action,params){
 const token=await page.evaluate(()=>window.mozaiksAuth.getAccessToken());
 const response=await page.request.post(`${apiURL}/api/modules/books/${action}`,{headers:{Authorization:'Bearer '+token},data:{params}});
 return {status:response.status(),data:await response.json()};
}
const mutation=(page,action)=>page.waitForResponse(r=>r.request().method()==='POST'&&new URL(r.url()).pathname===`/api/modules/books/${action}`);
// Required fields render a visible asterisk inside their associated label.
const titleField = scope => scope.getByLabel(/^Title\s*\*?$/);
async function add(page,title,notes){
 await titleField(page).fill(title);
 await page.getByLabel('Notes',{exact:true}).fill(notes);
 const pending=mutation(page,'create_book'); await page.getByRole('button',{name:'Add book',exact:true}).click();
 const response=await pending; expect(response.status()).toBe(200);
 const {item}=await response.json(); expect(item.book_id).toEqual(expect.any(String));
 await expect(page.getByRole('main').getByText(title,{exact:true}).filter({visible:true})).toBeVisible();
 return item;
}
async function select(page,title){
 const row=page.getByRole('main').locator('tr:visible, article:visible').filter({has:page.getByText(title,{exact:true})});
 await expect(row).toHaveCount(1); await row.getByRole('radio').check();
}

test('Reading List real sign-in, UI add/edit, durable reload and second-account isolation',async({page,browser},info)=>{
 test.setTimeout(120000);
 const progress=process.env.MOZAIKS_READING_LIST_PROGRESS;
 const project=info.project.name;
 function mark(stage){
  if(!progress||!['generated-desktop','generated-mobile'].includes(project)) return;
  try{writeFileSync(path.join(progress,project+'.'+stage),'',{flag:'wx',mode:0o600});}
  catch{} // Diagnostics must not alter the acceptance result.
 }
 mark('chromium_page_ready');
 info.annotations.push({type:'mozaiks.case_id',description:'route:/books'},
  {type:'mozaiks.route',description:'/books'},{type:'mozaiks.run_id',description:runId},
  {type:'mozaiks.candidate',description:JSON.stringify(profile.candidate)});
 const primary=info.project.name==='generated-mobile'?'bob':'alice', peer=primary==='alice'?'bob':'alice';
 const label=`Synthetic ${runId.slice(0,8)} ${info.project.name}`, errors=[], external=[];
 const network=createReadingListNetworkGuard(external,counts=>{
  if(!progress||!['generated-desktop','generated-mobile'].includes(project)) return;
  const target=path.join(progress,project+'.network-counts.json'), temporary=target+'.tmp';
  try{
   writeFileSync(temporary,JSON.stringify(counts),{flag:'wx',mode:0o600});
   renameSync(temporary,target);
  }catch{} // Category/count diagnostics cannot change the abort or final gate.
 });
 page.on('pageerror',e=>errors.push(e.message));
 // Refuse browser egress; the real local IdP and host stay unmocked.
 await page.context().route('**/*',network.handle);
 const actor=await signIn(page,primary,()=>mark('signin_surface_ready'));
 mark('signed_in');
 const token=await page.evaluate(()=>window.mozaiksAuth.getAccessToken());
 const shellResponse=await page.request.get(apiURL+'/api/shell-config?surface=platform',{headers:{Authorization:'Bearer '+token}});
 expect(shellResponse.status()).toBe(200); const config=await shellResponse.json();
 expect(config.appId).toBe(profile.candidate.app_id); expect(routeInventory(config.pages)).toEqual(routeInventory(profile.routes));
 await expect(page.getByRole('main').getByRole('heading',{name:'Reading List',exact:true}).first()).toBeVisible();
 mark('app_ready');
 const book=await add(page,label+' original','Synthetic initial notes'); expect(book.created_by).toBe(actor);
 await select(page,label+' original');
 await page.getByRole('button',{name:'Edit book',exact:true}).click();
 const dialog=page.getByRole('dialog'); await expect(dialog.getByRole('heading',{name:'Edit book',exact:true})).toBeVisible();
 await titleField(dialog).fill(label+' edited');
 await dialog.getByLabel('Notes',{exact:true}).fill('Synthetic edited notes');
 const changed=mutation(page,'update_book'); await dialog.getByRole('button',{name:'Save book',exact:true}).click();
 const changedResponse=await changed; expect(changedResponse.status()).toBe(200);
 expect((await changedResponse.json()).item.book_id).toBe(book.book_id);
 mark('crud_verified');
 const fresh=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/modules/books/list_books'&&r.status()===200);
 await page.reload(); await fresh;
 await expect(page.getByRole('main').getByText(label+' edited',{exact:true}).filter({visible:true})).toBeVisible();
 await expect(page.getByRole('main').getByText('Synthetic edited notes',{exact:true}).filter({visible:true})).toBeVisible();
 const own=await invoke(page,'get_books',{id:book.book_id}); expect(own.status).toBe(200);
 expect(own.data.item.title).toBe(label+' edited'); expect(own.data.item.created_by).toBe(actor);
 mark('reload_verified');
 const other=await browser.newContext({viewport:page.viewportSize()});
 try{
  const peerPage=await other.newPage();
  mark('peer_context_ready');
  peerPage.on('pageerror',e=>errors.push(e.message));
  await other.route('**/*',network.handle);
  const peerFresh=peerPage.waitForResponse(r=>new URL(r.url()).pathname==='/api/modules/books/list_books'&&r.status()===200);
  const outsider=await signIn(peerPage,peer); expect(outsider).not.toBe(actor);
  mark('peer_signed_in');
  await peerFresh;
  await expect(peerPage.getByRole('main').getByRole('heading',{name:'Reading List',exact:true}).first()).toBeVisible();
  mark('peer_list_ready');
  const peerBook=await add(peerPage,label+' peer','Synthetic peer notes'); expect(peerBook.created_by).toBe(outsider);
  mark('peer_own_add_verified');
  await expect(peerPage.getByText(label+' edited',{exact:true})).toHaveCount(0);
  const listed=await invoke(peerPage,'list_books',{}); expect(listed.status).toBe(200);
  expect(JSON.stringify(listed.data)).not.toContain(book.book_id);
  mark('peer_list_isolated');
  const read=await invoke(peerPage,'get_books',{id:book.book_id});
  expect(read.status===200?read.data.item===null:[403,404].includes(read.status)).toBe(true);
  mark('peer_direct_read_denied');
  const write=await invoke(peerPage,'update_book',{book_id:book.book_id,title:'Synthetic forbidden peer write',notes:'forbidden'});
  expect(write.status===200?write.data.item===null:[403,404].includes(write.status)).toBe(true);
  mark('peer_direct_write_denied');
  const ownerFresh=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/modules/books/list_books'&&r.status()===200);
  await page.reload(); await ownerFresh;
  await expect(page.getByRole('main').getByText(label+' edited',{exact:true}).filter({visible:true})).toBeVisible();
  await expect(page.getByText(label+' peer',{exact:true})).toHaveCount(0);
  const unchanged=await invoke(page,'get_books',{id:book.book_id}); expect(unchanged.data.item).toEqual(own.data.item);
  mark('owner_after_peer_verified');
  const anonymous=await peerPage.request.post(apiURL+'/api/modules/books/list_books',{data:{params:{}}});
  expect([401,403]).toContain(anonymous.status());
  mark('anonymous_denied');
 } finally {await other.close();}
 expect(errors).toEqual([]);
 mark('no_page_errors');
 expect(external).toEqual([]);
 mark('peer_isolation_verified');
 await info.attach('reading-list-keyless-legs',{body:JSON.stringify({normal_signin:true,add_edit_ui:true,
  reload_persistence:true,second_account_isolation:true,provider_calls:0,live_ag2:false,
  app_id:profile.candidate.app_id,bundle_sha256:profile.candidate.bundle_sha256}),contentType:'application/json'});
});
