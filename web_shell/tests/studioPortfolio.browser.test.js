import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {reactAlias} from './artifactPreviewFixture.js';
import {chromium, expect} from '@playwright/test';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';

const shell=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const root=path.dirname(shell);
const pages=path.join(root,'factory_app/app/admin/pages');
const registry={mrr:{unit:'currency_usd',label:'MRR'},arr:{unit:'currency_usd',label:'ARR'}};
const available=value=>({available:true,value});
const baseline={summary:{app:{name:'First app',description:'A real app description.',lifecycle_state:'building',
  current_build_run:{phase:'genesis',active_workflow_id:'ThemeCapture',updated_at:'2026-11-28T00:00:00Z'}}},
  usage:null,runs:null};
// A tab change, document link, or agent reply must never start a workflow.
const noWorkflow = {
  name: 'no-workflow',
  setup(builder) {
    builder.onResolve({ filter: /^@mozaiks\/chat-ui\/(hooks\/useWorkflowStart\.js|context\/ChatUIContext)$/ },
      args => ({ path: args.path, namespace: 'no-workflow' }))
    builder.onLoad({ filter: /.*/, namespace: 'no-workflow' }, () => ({ contents:
      'const user={id:"owner"}; export const useChatUI=()=>({user}); export const useWorkflowStart=()=>({startWorkflow(){throw Error("Unexpected workflow")}})' }))
  },
}
const png='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAAN0lEQVR4nO3QQREAMAgDQYokNKGpdstUBZ+Ngcvsqb4vFpebcQcIECBAgAABAgQIECBAgACBLzAE8wJrmpI3GgAAAABJRU5ErkJggg==';
const firstBrand={dashboard_app_id:'first',preview_images:{logo:png,banner:png}};
const brandingPath='/api/studio/apps/first/branding';

async function expectSummary(surface){
  for(const label of ['MRR','Active users','Runtime cost','Tokens','Chats']){
    const metric=surface.getByText(label,{exact:true});
    await expect(metric).toHaveCount(1);
    await expect(metric).toBeVisible();
    await expect(metric.locator('..')).toContainText(label==='MRR'?'$0.00':'Unavailable');
  }
}

test('portfolio and overview distinguish unavailable data from zero at phone and desktop widths',async t=>{
  const bundle=await build({
    stdin:{contents:`import React,{useState} from 'react';import {createRoot} from 'react-dom/client';
      import {BrowserRouter,Routes,Route} from 'react-router-dom';
      import Overview from ${JSON.stringify(path.join(pages,'AppOverviewPage.jsx'))};
      import Revenue from ${JSON.stringify(path.join(pages,'WorkspaceRevenuePage.jsx'))};
      import Integrations from ${JSON.stringify(path.join(pages,'PortfolioIntegrations.jsx'))};
      import Usage from ${JSON.stringify(path.join(pages,'WorkspaceUsagePage.jsx'))};
      import AppUsage from ${JSON.stringify(path.join(pages,'AppUsagePage.jsx'))};
      window.mozaiksAuth={getAccessToken:()=> 'fixture-token'};
      function Fixture(){const [revision,setRevision]=useState(0);window.replaceFixture=value=>{window.fixture=value;setRevision(x=>x+1)};
        const [,setReading]=useState(0);window.updateReading=value=>{window.fixture=value;setReading(x=>x+1)};
        const [session,setSession]=useState(0);window.studioSession=session;window.replaceSession=()=>setSession(x=>x+1);
        return <BrowserRouter><Routes key={revision}><Route path="/apps/:appId/overview" element={<Overview targetAppId={window.fixture.targetAppId} buildRegistryId={window.fixture.buildRegistryId}/>}/>
        <Route path="/revenue" element={<Revenue/>}/><Route path="/integrations" element={<Integrations/>}/>
        <Route path="/apps/:appId/usage" element={<AppUsage/>}/><Route path="/usage" element={<Usage/>}/></Routes></BrowserRouter>}
      createRoot(document.getElementById('root')).render(<Fixture/>);`,resolveDir:shell,loader:'jsx'},
    bundle:true,write:false,format:'esm',jsx:'automatic',loader:{'.js':'jsx','.png':'dataurl'},
    nodePaths:[path.join(shell,'node_modules')],
    alias:{react:path.join(shell,'node_modules/react'),'react-dom':path.join(shell,'node_modules/react-dom'),
      'react-router-dom':path.join(shell,'node_modules/react-router-dom'),'react-icons':path.join(shell,'node_modules/react-icons'),
      '@mozaiks/chat-ui/ui':path.join(root,'chat-ui/src/ui/index.js'),'@mozaiks/chat-ui/admin':path.join(root,'chat-ui/src/admin')},
    plugins:[noWorkflow,{name:'fixture-boundaries',setup(builder){
      builder.onResolve({filter:/^@mozaiks\/chat-ui$/},()=>({path:'chat',namespace:'fixture'}));
      builder.onResolve({filter:/^@mozaiks\/chat-ui\/workspace$|\/(useAppStudioData|useStudioSessionKey|useStudioAnalytics|useWorkspaceApps|useWorkspaceStudioData)\.js$/},args=>({path:args.path,namespace:'fixture'}));
      builder.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:
        args.path==='chat'?'export const useChatUI=()=>({user:{id:"solo-owner"}}); export const WorkflowChat=()=>null;':
        args.path.includes('useStudioSessionKey')?'export const useStudioSessionKey=()=>String(window.studioSession);':
        args.path.includes('useAppStudioData')?'export const useAppStudioData=(appId,registryId,options)=>{window.studioReadView=options?.view;window.studioSelection={appId,registryId};return {data:window.fixture.data,loading:false,error:null,dataMode:window.fixture.dataMode||"live",refresh:()=>{window.refreshedApp=appId}}};':
        args.path.includes('useStudioAnalytics')?'export const useAppAnalytics=appId=>{window.analyticsSelection=appId;return {data:window.fixture.analytics,refresh:()=>{window.refreshedAnalytics=appId}}};export const usePortfolioAnalytics=()=>({data:window.fixture.portfolio,loading:false,error:null,dataMode:window.fixture.dataMode||"live"});':
        args.path.includes('useWorkspaceApps')?'export const useWorkspaceApps=()=>({apps:window.fixture.apps,loading:false,error:null});':
        args.path.includes('useWorkspaceStudioData')?'export const useWorkspaceStudioData=()=>({apps:window.fixture.apps,workspaceRuns:[],workspaceUsage:window.fixture.usage,loading:false,error:null,dataMode:"live"});':
        'export const WorkspaceLayout=({children})=>children;'}));
    }}],
  });
  const stylesheet=path.join(shell,'styles.css');
  const styles=await postcss([tailwindcss()]).process((await fs.readFile(stylesheet,'utf8'))+'\n@source "'+pages.replaceAll('\\','/')+'";\n@source "'+path.join(root,'chat-ui/src/ui').replaceAll('\\','/')+'";',{from:stylesheet});
  const requests=[];
  const brandingReads=[];
  let branding=firstBrand;
  const server=http.createServer((req,res)=>{
    const url=new URL(req.url,'http://localhost');
    if(url.pathname.startsWith('/api/')){
      if(url.pathname.endsWith('/branding')){
        brandingReads.push({path:url.pathname,method:req.method,authorization:req.headers.authorization});
        res.setHeader('Content-Type','application/json');
        res.end(JSON.stringify(branding));
        return;
      }
      requests.push({app:url.searchParams.get('dashboard_app_id'),authorization:req.headers.authorization});
      res.setHeader('Content-Type','application/json');
      if(url.searchParams.get('dashboard_app_id')==='second'){res.statusCode=503;res.end('{}');}
      else res.end(JSON.stringify({connectors:[],declarations:[]}));
      return;
    }
    res.setHeader('Content-Type',url.pathname==='/fixture.js'?'text/javascript':'text/html');
    res.end(url.pathname==='/fixture.js'?bundle.outputFiles[0].text:'<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><style>'+styles.css+'</style><div id="root"></div><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve)}));
  const browser=await chromium.launch();t.after(()=>browser.close());
  const origin='http://127.0.0.1:'+server.address().port;
  for(const width of [390,1280]) await t.test(width+'px',async()=>{
    const page=await browser.newPage({viewport:{width,height:844}});page.setDefaultTimeout(5000);
    const fixture={data:{...baseline,registeredApp:{app_id:'first',build_registry_id:'build-first',chat_app_id:'studio'}},analytics:{registry,metrics:{mrr:available(0),active_users:{available:false,value:0}}},
      portfolio:{registry,apps:[{app_id:'factory-first',dashboard_app_id:'first',name:'First app',metrics:{mrr:available(0)}},
        {app_id:'factory-second',dashboard_app_id:'second',name:'Second app',metrics:{mrr:{available:false,value:0}}}]},
      apps:[{app_id:'first',name:'First app'},{app_id:'second',name:'Second app'}],usage:null};
    try{
      branding=firstBrand;
      const initialReads=brandingReads.length;
      const externalImages=[];
      await page.route('https://example.invalid/**',route=>{
        externalImages.push(route.request().url());
        return route.abort();
      });
      await page.addInitScript(value=>{window.fixture=value},fixture);
      await page.goto(origin+'/apps/first/overview');
      const header=page.locator('header[data-studio-overview]');
      const logo=header.locator('[data-studio-logo]');
      const banner=header.locator('img[data-studio-banner]');
      await expect(header).toContainText('First app');
      await expect(header).toContainText('A real app description.');
      await expect(page.getByRole('link',{name:'Branding',exact:true})).toHaveAttribute('href','/apps/first/branding');
      await expect(page.getByRole('link',{name:'Open Project: Genesis Build · Theme Capture',exact:true})).toHaveAttribute('href','/apps/first/building');
      for(const image of [logo.locator('img'),banner]){
        await expect(image).toHaveAttribute('src',png);
        await expect.poll(()=>image.evaluate(element=>element.naturalWidth)).toBe(32);
      }
      assert.equal(brandingReads.length,initialReads+1);
      const composer=page.getByRole('textbox',{name:'Ask about this app'});
      await expect(composer).toBeEnabled();
      await expect(header.getByRole('link',{name:/MRR/})).toHaveAttribute('href','/apps/first/revenue');
      const highlights=header.getByRole('navigation',{name:'App highlights'});
      await expect(highlights.getByRole('link')).toHaveCount(1);
      await expect(highlights).toContainText('$0.00');
      // This fixture omits the workspace header and page padding.
      const original=page.viewportSize();
      const laptop={width:1366,height:768};
      const chromeHeight=96;
      if(width>=768) await page.setViewportSize(laptop);
      const question=page.getByRole('group',{name:'Private chat'});
      const send=page.getByRole('button',{name:'Send message',exact:true});
      const field=await composer.boundingBox();
      const panel=await question.boundingBox();
      assert.ok(panel.height<=260,'The first question must not reserve space for a transcript');
      for(const control of [field,await send.boundingBox()]){
        assert.ok(control.y+control.height+chromeHeight<=page.viewportSize().height,'Keep the whole composer above the fold');
      }
      await composer.fill('My first question');
      assert.equal((await composer.boundingBox()).y,field.y,'Typing should not move the input');
      await composer.fill('');
      await page.setViewportSize(original);
      await expect(header.locator('[data-studio-cover]')).toHaveCount(0);
      const details=header.getByRole('button',{name:/app details/});
      await expect(details).toHaveCount(0);
      const longDescription='A real app description. '.repeat(6);
      await page.evaluate(value=>window.updateReading(value),{...fixture,data:{...fixture.data,
        summary:{app:{...baseline.summary.app,description:longDescription}}}});
      await expect(header).toContainText(longDescription.trim());
      if(width===390){
        await expect(details).toHaveAttribute('aria-expanded','false');
        const compactHeight=(await header.boundingBox()).height;
        await details.press('Enter');
        await expect(details).toHaveAttribute('aria-expanded','true');
        assert.ok((await header.boundingBox()).height>compactHeight);
        await details.press('Space');
        await expect(details).toHaveAttribute('aria-expanded','false');
        assert.equal((await header.boundingBox()).height,compactHeight);
      }else await expect(details).toHaveCount(0);
      await page.getByRole('button',{name:'What should I test first?'}).click();
      await expect(composer).toBeFocused();
      await expect(composer).toHaveValue('What should I test first?');
      const measured={...fixture,analytics:{registry,metrics:{mrr:available(36),active_users:available(18)}},
        data:{...fixture.data,usage:{totals:{total_tokens:1280,estimated_cost_usd:1.25}}}};
      await page.evaluate(value=>window.updateReading(value),measured);
      await expect(highlights.getByRole('link')).toHaveCount(4);
      await expect(header.getByRole('link',{name:/Runtime cost/})).toContainText('$1.25');
      await expect(header.getByRole('link',{name:/Tokens/})).toHaveAttribute('href','/apps/first/usage');
      await expect(header.getByRole('link',{name:/Active users/})).toHaveAttribute('href','/apps/first/audience');
      await page.evaluate(value=>window.updateReading(value),{...measured,analytics:{...measured.analytics,app:{app_id:'other'}},
        data:{...measured.data,usage:{...measured.data.usage,app_id:'other'}}});
      await expect(highlights).toHaveCount(0);
      await page.evaluate(value=>window.updateReading(value),fixture);
      await expect(composer).toHaveValue('What should I test first?');
      await composer.fill('');
      await expect(page.getByText(/Next step|Readiness board|App intelligence/)).toHaveCount(0);
      await expect(page.getByRole('button',{name:'Add cover'})).toHaveCount(0);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
      if(process.env.STUDIO_PORTFOLIO_EVIDENCE_DIR){
        await fs.mkdir(process.env.STUDIO_PORTFOLIO_EVIDENCE_DIR,{recursive:true});
        await page.screenshot({path:path.join(process.env.STUDIO_PORTFOLIO_EVIDENCE_DIR,'overview-'+width+'.png'),fullPage:true});
      }
      const metrics=page.getByRole('button',{name:'Metrics',exact:true});
      await metrics.focus();
      await page.keyboard.press('Enter');
      const dialog=page.getByRole('dialog',{name:'Metrics',exact:true});
      await expect(dialog).toBeVisible();
      await expectSummary(dialog);
      for(const name of ['Revenue','Audience','Usage']){
        await expect(dialog.getByRole('link',{name,exact:true})).toHaveAttribute('href','/apps/first/'+name.toLowerCase());
      }
      assert.ok(await dialog.evaluate(element=>element.scrollWidth<=element.clientWidth));
      await dialog.getByRole('button',{name:'Refresh',exact:true}).focus();
      await page.keyboard.press('Space');
      await expect.poll(()=>page.evaluate(()=>[window.refreshedApp,window.refreshedAnalytics])).toEqual(['first','first']);
      await page.keyboard.press('Escape');
      await expect(dialog).toHaveCount(0);
      await composer.fill('Private draft');
      await page.evaluate(()=>window.replaceSession());
      await expect(composer).toHaveValue('');
      if(width>=768){
        await page.setViewportSize(laptop);
        await composer.fill('What should I test?');
        await send.click();
        await expect(composer).toHaveCount(0);
        const thread=await question.boundingBox();
        assert.ok(thread.height>panel.height,'Sending should expand the conversation');
        assert.ok(thread.y+thread.height+chromeHeight<=laptop.height,'Keep the conversation above the fold');
        await page.setViewportSize(original);
      }

      // Replace the owner on the same route. Artwork must not survive the session change.
      const afterPaint=()=>page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
      await afterPaint();
      for(const response of [
        {dashboard_app_id:'first'},
        {dashboard_app_id:'first',preview_images:{logo:'https://example.invalid/logo.png',banner:'data:image/svg+xml;base64,PHN2Zy8+'}},
        {...firstBrand,dashboard_app_id:'second'},
        {dashboard_app_id:'first',preview_images:{logo:'data:image/png;base64,iVBORw0KGgoA'}},
      ]){
        branding=response;
        const [loaded]=await Promise.all([
          page.waitForResponse(origin+brandingPath),
          page.evaluate(()=>window.replaceSession()),
        ]);
        await loaded.finished();
        await afterPaint();
        await expect(logo).toHaveText('FA');
        await expect(header.locator('[data-studio-cover]')).toBeVisible();
        await expect(header.locator('img')).toHaveCount(0);
      }
      assert.deepEqual(externalImages,[]);
      branding=firstBrand;
      const beforeBridge=brandingReads.length;
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,targetAppId:'factory-target',buildRegistryId:'registry-target'});
      await expect.poll(()=>page.evaluate(()=>window.studioSelection)).toEqual({appId:'factory-target',registryId:'registry-target'});
      assert.equal(await page.evaluate(()=>window.analyticsSelection),'first');
      await expect(page.getByRole('link',{name:'Open Project: Genesis Build · Theme Capture',exact:true})).toHaveAttribute('href','/apps/first/building');
      await expect(page.getByRole('tab',{name:'Agent Chat'})).toHaveCount(0);
      await expectSummary(page);
      await afterPaint();
      assert.equal(brandingReads.length,beforeBridge);
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,dataMode:'demo'});
      await expect(header.getByText('Demo data',{exact:true})).toBeVisible();
      await expect(logo).toHaveText('FA');
      await expect(page.getByRole('link',{name:'Branding',exact:true})).toHaveCount(0);
      await afterPaint();
      assert.equal(brandingReads.length,beforeBridge);
      const noPhase={...fixture,data:{...baseline,summary:{app:{name:'First app',lifecycle_state:'draft'}}}};
      await page.evaluate(value=>window.replaceFixture(value),noPhase);
      await expect(page.getByRole('link',{name:/Open Project:/})).toHaveCount(0);
      await page.goto(origin+'/revenue');
      const first=page.getByRole('link',{name:'First app',exact:true});
      await expect(first).toHaveAttribute('href','/apps/first/revenue');
      const visibleRows=page.locator(width<768?'article':'tbody tr');
      await expect(visibleRows.filter({hasText:'First app'})).toContainText('$0.00');
      await expect(visibleRows.filter({hasText:'Second app'})).toContainText('Unavailable');
      await page.goto(origin+'/integrations');
      await expect(page.getByText('0 connections · 0 build requirements',{exact:true}).filter({visible:true})).toBeVisible();
      await expect(page.getByText('Unavailable',{exact:true}).filter({visible:true})).toBeVisible();
      await expect(page.getByRole('link',{name:'First app',exact:true})).toHaveAttribute('href','/apps/first/integrations');
      await page.goto(origin+'/usage');
      await expect(page.getByText('Usage records could not be loaded.',{exact:true})).toBeVisible();
      await expect(page.getByText('$0.00',{exact:true})).toHaveCount(0);
      const usage={cost_source:'mixed',pricing_health:{status:'unpriced_models'},totals:{llm_calls:2},
        by_run:[{app_id:'first',chat_id:'one',prompt_tokens:100,completion_tokens:20,estimated_cost_usd:2,llm_calls:1},
          {app_id:'second',chat_id:'two',prompt_tokens:10,completion_tokens:5,estimated_cost_usd:0,llm_calls:1}],
        events:[{app_id:'first',cost_source:'provider_supplied'},{app_id:'second',cost_source:'not_configured'}]};
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,usage});
      const usageRows=page.locator(width<768?'article':'tbody tr');
      await expect(usageRows.filter({hasText:'First app'})).toContainText('$2.00');
      await expect(usageRows.filter({hasText:'Second app'})).toContainText('Unavailable');
      await page.goto(origin+'/apps/first/usage');
      await expect.poll(()=>page.evaluate(()=>window.studioReadView)).toBe('usage');
      await expect(page.getByText('App Token Usage Unavailable',{exact:true})).toBeVisible();
      await expect(page.getByText('$0.00',{exact:true})).toHaveCount(0);
      await expect(page.getByText('No workflow activity yet',{exact:true})).toHaveCount(0);
      const zeroUsage={totals:{prompt_tokens:0,completion_tokens:0,total_tokens:0,estimated_cost_usd:0,llm_calls:0},by_run:[],by_workflow:[]};
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,data:{...baseline,usage:zeroUsage,stats:{tracked_chats:0}}});
      await expect(page.getByText('App Token Usage Unavailable',{exact:true})).toHaveCount(0);
      await expect(page.getByText('$0.00',{exact:true}).first()).toBeVisible();
      await page.getByRole('button',{name:'Chats',exact:true}).click();
      await expect(page.getByText('Tracked chats',{exact:true}).locator('..')).toContainText('0');
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,data:{...baseline,usage:zeroUsage,stats:null}});
      await page.getByRole('button',{name:'Chats',exact:true}).click();
      await expect(page.getByText('Tracked chats',{exact:true}).locator('..')).toContainText('Unavailable');
      const unpriced={totals:{...zeroUsage.totals,total_tokens:10,llm_calls:1},cost_source:'not_configured',
        pricing_health:{status:'unpriced_models'},by_run:[{chat_id:'one',workflow_name:'Workflow One',total_tokens:10,estimated_cost_usd:0,llm_calls:1}]};
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,data:{...baseline,usage:unpriced,stats:{tracked_chats:1}}});
      await expect(page.getByText('$0.00',{exact:true})).toHaveCount(0);
      await expect(page.getByText('$0.0000',{exact:true})).toHaveCount(0);
      await expect(page.getByText('Unavailable',{exact:true}).first()).toBeVisible();
      await expect(page.getByText('Cost is unavailable because one or more recorded models are not priced. Refresh the provider catalog or set a pricing override.',{exact:true})).toBeVisible();
      await expect(page.getByText(/Cost estimates show/)).toHaveCount(0);
      await page.getByRole('button',{name:'Tokens',exact:true}).click();
      await expect(page.getByText('Total tokens',{exact:true}).locator('..')).toContainText('10');
      await page.goto(origin+'/revenue');
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,dataMode:'demo'});
      await expect(page.getByText('Demo data',{exact:true})).toBeVisible();
    }finally{await page.close()}
  });
  assert.ok(requests.length>=4);
  assert.ok(requests.every(req=>['first','second'].includes(req.app)&&req.authorization==='Bearer fixture-token'));
  for(const read of brandingReads) assert.deepEqual(read,{path:brandingPath,method:'GET',authorization:'Bearer fixture-token'});
});

function privateBundle(workflow = noWorkflow) {
  const overview = path.join(pages, 'PrivateAppOverview.jsx')
  return build({
    stdin: { loader: 'jsx', resolveDir: shell, contents: [
      "import { useState } from 'react'",
      "import { createRoot } from 'react-dom/client'",
      "import { BrowserRouter } from 'react-router-dom'",
      'import { PrivateAppOverview, StudioPrivateOverview } from ' + JSON.stringify(overview),
      'window.mozaiksAuth = { getAccessToken: () => "fixture-owner" }',
      'function View() {',
      '  const [project, setProject] = useState("lesson-ledger")',
      '  const [state, setState] = useState({ lifecycle: "review" })',
      '  window.updateOwner = setState',
      '  window.changeApp = setProject',
      '  const saved = new URLSearchParams(location.search).get("restore")',
      '  const protect = new URLSearchParams(location.search).has("review")',
      '  if (saved) return <PrivateAppOverview actorId="owner" dashboardAppId="lesson-ledger"',
      '    advisor={{ workflow: "StudioAdvisor", appId: "studio", projectRegistryId: "build", overviewReviews: protect }}',
      '    mentions={{initialConversationId:saved === "draft" ? null : saved,',
      '      load: () => { window.lookedUp = true }, send: () => { window.delivered = true },',
      '      onConversationChange: change => { window.selection = change },',
      '      messages:[{conversationId:saved === "draft" ? null : saved, id:"saved", role:"agent", agentName:"Oak",',
      '        content:"Saved response",timestamp:"2026-01-02T10:00:00Z"}]}} />',
      '  if (project === "embedded") return <PrivateAppOverview actorId="owner" dashboardAppId="my-app" name="My app"',
      '    showHighlights targetAppId="target" buildRegistryId="build" projectExtras={<p>Owner operations</p>} {...state}',
      '    advisor={{ workflow: "StudioAdvisor", replyAgent: "AdvisorAgent", appId: "studio", projectRegistryId: "build" }} />',
      '  if (project === "fresh") return <StudioPrivateOverview dashboardAppId={project}',
      '    registeredApp={{app_id: project, lifecycle_state:"draft", build_registry_id:"registry-fresh", chat_app_id:"studio"}} />',
      '  if (project === "unlinked") return <PrivateAppOverview actorId="owner" dashboardAppId={project} />',
      '  if (project === "reply-actions") return <PrivateAppOverview actorId="owner" dashboardAppId={project}',
      '    advisor={{ workflow: "StudioAdvisor", replyAgent: "AdvisorAgent", appId: "studio", projectRegistryId: "build" }}',
      '    replyActions={reply => <p data-reply="">{reply}</p>} />',
      '  return project && <StudioPrivateOverview dashboardAppId={project} name="Lesson Ledger"',
      '    registeredApp={{app_id: project, lifecycle_state:"building", active_workflow_id:"ThemeCapture", active_chat_id:"design-chat", build_registry_id: "registry-" + project, chat_app_id: "studio"}} />',
      '}',
      'createRoot(document.getElementById("root")).render(<BrowserRouter><View /></BrowserRouter>)',
    ].join('\n') },
    bundle: true, write: false, jsx: 'automatic', format: 'esm', loader: { '.js': 'jsx', '.png': 'dataurl' },
    nodePaths: [path.join(shell, 'node_modules')],
    alias: { ...reactAlias, '@mozaiks/chat-ui/ui': path.resolve(shell, '../chat-ui/src/ui/index.js') },
    plugins: [workflow, { name: 'session-boundary', setup(builder) {
      builder.onResolve({ filter: /^@mozaiks\/chat-ui(\/workspace|\/providers\/NavigationProvider)?$/ }, () => ({ path: 'chat', namespace: 'fixture' }))
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({
        resolveDir: shell, loader: 'jsx', contents: [
          'export const WorkspaceLayout = ({children}) => children',
          'const setPageHasAssistant = active => { window.assistant = active }',
          "import { createContext } from 'react'",
          'export const NavigationContext = createContext(null)',
          'const user = {id: "owner"}',
          'export const useChatUI = () => ({ user, setPageHasAssistant })',
          'export const WorkflowChat = props => {',
          '  window.started = props.onSessionChange; window.latest = props.onLatestMessage',
          '  return <><output>{JSON.stringify(props)}</output><input aria-label="Next question" /></>',
          '}',
        ].join('\n'),
      }))
    } }],
  })
}

test('Project only opens a completed build request in the originating selection', async t => {
  // Hold the successful response body after fetch. Exercise the real navigation hook,
  // including the case where aborting a fetch can no longer prevent a response.
  const bundle = await privateBundle({
    name: 'held-build',
    setup(builder) {
      builder.onResolve({ filter: /^@mozaiks\/chat-ui\/hooks\/useWorkflowStart\.js$/ },
        () => ({ path: path.resolve(root, 'chat-ui/src/hooks/useWorkflowStart.js') }))
      builder.onResolve({ filter: /\/context\/ChatUIContext$/ }, () => ({ path: 'chat', namespace: 'fixture' }))
      builder.onResolve({ filter: /^\.\.\/adapters\/api$/ }, () => ({ path: 'api', namespace: 'held-build' }))
      builder.onLoad({ filter: /.*/, namespace: 'held-build' }, () => ({ contents:
        'export async function authFetch(url, init) { window.buildRequests.push([url, JSON.parse(init.body)]);' +
        ' return { ok: true, json: () => new Promise(resolve => { window.releaseBuild = resolve }) } }' }))
    },
  })
  const browser = await chromium.launch()
  t.after(() => browser.close())
  for (const selection of ['Agent Chat', 'another app', 'same project']) await t.test(selection, async t => {
    const page = await browser.newPage()
    t.after(() => page.close())
    page.setDefaultTimeout(5000)
    await page.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="root"></div><script type="module" src="/app.js"></script>' })
      if (url.pathname === '/app.js') return route.fulfill({ contentType: 'application/javascript', body: bundle.outputFiles[0].text })
      if (url.pathname === '/api/studio/apps/fresh/launch') return route.fulfill({ json: { status: 'no_build' } })
      if (url.pathname === '/api/studio/build/history') return route.fulfill({ json: { app_id: 'fresh', artifact_versions: [] } })
      return route.abort()
    })
    await page.goto('https://studio.test')
    await page.evaluate(() => { window.buildRequests = []; window.changeApp('fresh') })
    await page.getByRole('tab', { name: 'Project' }).click()
    await page.getByRole('button', { name: 'Start build' }).click()
    await page.waitForFunction(() => Boolean(window.releaseBuild))
    if (selection === 'Agent Chat') await page.getByRole('tab', { name: 'Agent Chat' }).click()
    if (selection === 'another app') await page.evaluate(() => window.changeApp('unlinked'))
    if (selection !== 'same project') await expect(page.getByRole('tab', { name: 'Agent Chat', selected: true })).toBeVisible()
    await page.evaluate(() => window.releaseBuild({ workflow_id: 'ValueEngine', chat_id: 'new-chat' }))
    assert.equal(page.url(), 'https://studio.test/' + (selection === 'same project' ? 'chat?mode=workflow&workflow=ValueEngine&chat_id=new-chat' : ''))
    assert.deepEqual(await page.evaluate(() => window.buildRequests.map(([url, body]) =>
      [url, body.trigger_source, body.workflow_id, body.build_registry_id])), [['/api/workflows/trigger', 'manual', 'ValueEngine', 'registry-fresh']])
  })
})

test('private Overview keeps chat scoped across Project, history, and project changes', async t => {
  const bundle = await privateBundle()
  const browser = await chromium.launch()
  t.after(() => browser.close())
  for (const width of [390, 820, 1280]) {
    await t.test(width + 'px', t => checkPrivateOverview(t, browser, bundle, width))
  }
})

async function checkPrivateOverview(t, browser, bundle, width) {
  const page = await browser.newPage({ viewport: { width, height: 844 } })
  t.after(() => page.close())
  page.setDefaultTimeout(4000)
  const errors = [], requests = []
  let revoked = false
  let analyticsTarget = 'target'
  let ownerId = 'owner', rowTarget = 'target', buildRegistry = 'build', run = null
  let imported = false
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="root"></div><script type="module" src="/app.js"></script>' })
    if (url.pathname === '/app.js') return route.fulfill({ contentType: 'application/javascript', body: bundle.outputFiles[0].text })
    requests.push([url.pathname + url.search, request.headers().authorization])
    if (url.pathname === '/api/studio/analytics/apps/my-app') return route.fulfill({ json: {
      app: { app_id: analyticsTarget }, registry, metrics: { mrr: available(36), paying_users: available(0) },
    } })
    if (url.pathname === '/api/studio/apps') return route.fulfill({ json: { apps: [
      { app_id: 'target', build_registry_id: buildRegistry, owner_user_id: ownerId,
        status: imported ? 'active' : run ? 'building' : 'draft', current_build_run: run, chat_app_id: 'studio' },
    ] } })
    if (url.pathname === '/api/studio/apps/my-app/launch') return route.fulfill({ json: imported ? { status: 'no_build' } : {
      status: 'ready', artifact_version_id: 'bundle-4', filename: 'target-bundle-4.zip',
    } })
    if (url.pathname === '/api/studio/apps/my-app/launch/bundle-4/download') return route.fulfill({
      contentType: 'application/zip', body: 'fixture-only',
    })
    if (url.pathname === '/api/studio/apps/lesson-ledger/launch') return route.fulfill({ json: { status: 'no_build' } })
    if (url.pathname === '/api/studio/build/history' && url.searchParams.get('build_registry_id') === 'build') {
      return route.fulfill({ json: { app_id: 'target', artifact_versions: imported ? [] : [
        { id: 'design?2', app_id: rowTarget, build_family: 'design_docs', version_number: 2 },
        { id: 'design?1', app_id: rowTarget, build_family: 'design_docs', version_number: 1 },
        { id: 'deleted', app_id: rowTarget, build_family: 'concept', lifecycle_status: 'deleted' },
      ] } })
    }
    if (url.pathname === '/api/studio/build/history') return route.fulfill({ json: {
      app_id: 'lesson-ledger', artifact_versions: [
        { id: 'brief?2', app_id: 'lesson-ledger', build_family: 'concept', version_number: 2 },
        { id: 'internal', app_id: 'lesson-ledger', build_family: 'source_context_bundle' },
      ],
    } })
    if (url.pathname === '/api/studio/apps/lesson-ledger/advisor/prior/review') return route.fulfill({ json: {
      state: 'pending', type: 'workflow', action_id: 'revise', version: 'a'.repeat(64),
      requires_confirmation: true, label: 'Review design', message: 'Review?',
    } })
    if (url.pathname === '/api/studio/apps/lesson-ledger/advisor/sessions') return route.fulfill({ json: {
      sessions: revoked ? [] : [
        { chat_id: 'prior', label: 'How is my app doing?', updated_at: '2026-01-02T10:00:00Z' },
        { chat_id: 'current', label: 'My current chat', updated_at: '2026-01-03T10:00:00Z' },
      ],
    } })
    return route.abort()
  })
  await page.goto('https://studio.test')
  const composer = page.getByRole('textbox', { name: 'Ask about this app' })
  const workflow = page.locator('output')
  const chat = page.getByRole('tab', { name: 'Agent Chat' })
  await expect(composer).toBeEditable()
  await page.getByRole('button', { name: 'What’s next?' }).click()
  await expect(composer).toBeFocused()
  await expect(composer).toHaveValue('What’s next?')
  await expect(workflow).toHaveCount(0)
  assert.equal(await page.evaluate(() => window.assistant), true)
  assert.deepEqual(requests, [])
  await chat.press('ArrowRight')
  const project = page.getByRole('tab', { name: 'Project', exact: true })
  await expect(project).toBeFocused()
  await expect(page.getByRole('tab')).toHaveText(['Agent Chat', 'Project'])
  const panel = page.getByRole('tabpanel', { name: 'Project' })
  await expect(panel.getByRole('link', { name: 'Open Idea & value' })).toHaveAttribute('href', '/apps/lesson-ledger/building?document=brief%3F2')
  await expect(panel.getByRole('link', { name: /^Open / })).toHaveCount(1)
  await expect(panel.getByRole('link', { name: 'Continue build' })).toHaveAttribute('href', /design-chat/)
  await expect(panel.getByRole('list', { name: 'Build steps' })).toBeVisible()
  await expect(panel.getByText('All versions (1)')).toBeVisible()
  await expect(workflow).toHaveCount(0)
  await page.keyboard.press('Home')
  await expect(chat).toBeFocused()
  await expect(composer).toHaveValue('What’s next?')
  await composer.press('Enter')
  const first = JSON.parse(await workflow.innerText())
  assert.equal(first.appId, 'studio')
  assert.equal(first.userId, 'owner')
  assert.equal(first.workflow, 'StudioAdvisor')
  assert.equal(first.initialMessage, 'What’s next?')
  assert.equal(first.freshSession, true)
  assert.deepEqual(first.initialContext, { project_registry_id: 'registry-lesson-ledger' })
  await page.evaluate(() => window.started('current'))
  const draft = page.getByRole('textbox', { name: 'Next question' })
  await draft.fill('Do not lose this follow-up')
  const history = page.getByRole('button', { name: 'Chat history' })
  await history.press('Enter')
  const prior = page.getByRole('button', { name: /How is my app doing/ })
  await prior.press('Escape')
  await expect(page.getByRole('dialog', { name: 'Chat history' })).toHaveCount(0)
  await expect(history).toBeFocused()
  await history.press('Enter')
  await page.getByRole('button', { name: 'My current chat' }).press('Enter')
  await expect(page.getByRole('dialog', { name: 'Chat history' })).toHaveCount(0)
  await expect(history).toBeFocused()
  await expect(draft).toHaveValue('Do not lose this follow-up')
  assert.equal(JSON.parse(await workflow.innerText()).existingChatId, undefined)
  await history.press('Enter')
  await expect(prior).toBeVisible()
  revoked = true
  await prior.press('Enter')
  await expect(page.getByRole('alert')).toContainText('Couldn’t load')
  assert.equal(JSON.parse(await workflow.innerText()).existingChatId, undefined)
  revoked = false
  await page.getByRole('button', { name: 'Try again' }).click()
  await prior.press('Enter')
  await expect(workflow).toContainText('prior')
  await expect(page.getByRole('group', { name: 'Private chat' })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(draft).toBeFocused()
  const resumed = JSON.parse(await workflow.innerText())
  assert.equal(resumed.existingChatId, 'prior')
  assert.equal(resumed.initialMessage, undefined)
  assert.equal(resumed.freshSession, false)
  await page.getByRole('button', { name: 'New chat' }).click()
  await expect(composer).toBeFocused()
  await composer.fill('Private draft')
  await page.evaluate(() => window.changeApp('other-app'))
  await expect(composer).toHaveValue('')
  await page.evaluate(() => window.changeApp('reply-actions'))
  await expect(page.getByRole('button', { name: 'Chat history' })).toHaveCount(0)
  await composer.fill('What changed?')
  await composer.press('Enter')
  await expect(workflow).toContainText('What changed?')
  const reply = page.locator('[data-reply]')
  const final = { sender: 'assistant', agentName: 'AdvisorAgent', content: 'Your answer' }
  for (const invalid of [{ isStreaming: true }, { sender: 'user' }, { agentName: 'ProjectFactsAgent' }, { content: '' }]) {
    await page.evaluate(message => window.latest(message), final)
    await expect(reply).toHaveText('Your answer')
    await page.evaluate(message => window.latest(message), { ...final, ...invalid })
    await expect(reply).toHaveCount(0)
  }
  await page.evaluate(() => window.changeApp('unlinked'))
  await expect(page.getByText(/Chat will be available/)).toBeVisible()
  await project.click()
  await expect(panel).toContainText('once a build is linked')
  await expect(panel.getByRole('link')).toHaveCount(0)
  await expect.poll(() => page.evaluate(() => window.assistant)).toBe(false)
  await page.evaluate(() => window.changeApp(null))
  await expect.poll(() => page.evaluate(() => window.assistant)).toBe(false)
  assert.deepEqual(requests, [
    ['/api/studio/build/history?build_registry_id=registry-lesson-ledger&limit=100', 'Bearer fixture-owner'],
    ['/api/studio/apps/lesson-ledger/launch', 'Bearer fixture-owner'],
    ...Array.from({ length: 7 }, () => ['/api/studio/apps/lesson-ledger/advisor/sessions', 'Bearer fixture-owner']),
  ])
  requests.length = 0
  const owner = state => page.evaluate(value => window.updateOwner(value), { lifecycle: 'active', ...state })
  const figures = page.getByRole('navigation', { name: 'App highlights' })
  await page.evaluate(() => window.changeApp('embedded'))
  await expect(page.getByRole('button', { name: 'What should I review?' })).toBeVisible()
  await owner({ checking: true })
  await expect(chat).toBeHidden()
  await owner({ buildRegistryId: null })
  await expect(chat).toBeVisible()
  await expect(figures).toHaveCount(0)
  assert.deepEqual(requests, [])
  await owner({})
  await expect(figures.getByRole('link')).toHaveCount(2)
  await expect(figures.getByRole('link', { name: /MRR/ })).toHaveAttribute('href', '/apps/my-app/revenue')
  await expect(figures.getByRole('link', { name: /Paying users/ })).toContainText('0')
  await page.getByRole('button', { name: 'How do I welcome users?' }).press('Enter')
  await expect(composer).toBeFocused()
  await expect(composer).toHaveValue('How do I welcome users?')
  await expect(workflow).toHaveCount(0)
  assert.deepEqual(requests, [['/api/studio/analytics/apps/my-app?period=30d&reference=dashboard', 'Bearer fixture-owner']])
  await owner({ checking: true })
  await expect(figures).toHaveCount(0)
  analyticsTarget = 'different'
  const checked = page.waitForResponse('**/api/studio/analytics/apps/my-app?*')
  await owner({})
  await checked
  await expect(composer).toHaveValue('How do I welcome users?')
  await expect(figures).toHaveCount(0)

  await page.evaluate(() => {
    window.lookups = 0
    window.addressed = []
    let connected = false
    const mentions = {
      load: async () => {
        window.lookups++
        return {
          options: [{ id: 'one', label: 'Oak', disabled: !connected, disabledReason: connected ? '' : 'Connect Oak first.' }],
          manage: { label: 'Manage agents', onSelect: () => { connected = true } },
        }
      },
      send: async ({ option, text, conversationId }) => {
        window.addressed.push([option.id, text, conversationId])
        if (window.addressed.length === 1) throw new Error('Delivery failed. Try again.')
        const row = { agentName: option.label, conversationId, timestamp: new Date().toISOString() }
        const question = { ...row, id: 'q', role: 'user', content: text }
        window.updateOwner({ lifecycle: 'active', mentions: { ...mentions, messages: [{ ...question, pending: true }] } })
        window.deliverReply = () => window.updateOwner({ lifecycle: 'active', mentions: { ...mentions, messages: [
          question,
          { ...row, id: 'a', role: 'agent', content: '<b>Start small</b>' },
          { ...row, id: 'other', role: 'agent', content: 'Different conversation', conversationId: 'different' },
        ] } })
      },
    }
    window.updateOwner({ lifecycle: 'active', mentions })
  })
  const trigger = page.getByRole('button', { name: 'Mention an agent' })
  const list = page.getByRole('listbox', { name: 'Agents you can mention' })
  await expect(trigger).toBeVisible()
  assert.equal(await page.evaluate(() => window.lookups), 0)
  await composer.fill('@oak What now?')
  await composer.press('Enter')
  await expect(page.getByText('Connect Oak first.', { exact: true })).toBeVisible()
  await expect(composer).toHaveValue('@oak What now?')
  await composer.fill('Private draft')
  await trigger.click()
  await expect(list.getByRole('option', { name: /^Oak/ })).toBeDisabled()
  await composer.press('Enter')
  await expect(list).toHaveCount(0)
  await composer.press('Enter')
  await expect(composer).toHaveValue('Private draft')
  await expect(workflow).toHaveCount(0)
  await trigger.click()
  await list.getByRole('option', { name: 'Manage agents' }).click()
  assert.deepEqual(await page.evaluate(() => window.addressed), [])
  await composer.fill('@')
  await expect(list.getByRole('option', { name: 'Oak', exact: true })).toBeVisible()
  await composer.press('ArrowDown')
  await composer.press('ArrowUp')
  await composer.press('Enter')
  await expect(composer).toHaveValue('@Oak ')
  assert.deepEqual(await page.evaluate(() => window.addressed), [])
  await composer.pressSequentially('What now?')
  await composer.press('Enter')
  await expect(page.getByText('Delivery failed. Try again.')).toBeVisible()
  await expect(composer).toHaveValue('@Oak What now?')
  await composer.press('Enter')
  await expect(composer).toHaveValue('')
  const log = page.getByRole('log', { name: 'Agent messages' })
  await expect(log.getByRole('status')).toHaveText('Waiting for a reply…')
  await composer.fill('Follow-up draft')
  await composer.focus()
  await page.evaluate(() => window.deliverReply())
  await expect(log.locator('.agent-message .message-body')).toHaveText('<b>Start small</b>')
  await expect(log.locator('.user-message .message-body')).toHaveText('What now?')
  await expect(log.locator('b')).toHaveCount(0)
  await expect(log.getByRole('status')).toHaveCount(0)
  await expect(composer).toBeFocused()
  await expect(composer).toHaveValue('Follow-up draft')
  await expect(page.getByText('<b>Start small</b>', { exact: true })).toBeVisible()
  await expect(page.getByText('Different conversation')).toHaveCount(0)
  assert.deepEqual(await page.evaluate(() => window.addressed), [['one', 'What now?', null], ['one', 'What now?', null]])
  await expect(workflow).toHaveCount(0)

  requests.length = 0
  ownerId = 'other-owner'
  await project.click()
  await expect(panel.getByRole('alert')).toContainText('Couldn’t verify')
  ownerId = 'owner'
  buildRegistry = 'other-build'
  const denied = page.waitForResponse('**/api/studio/apps')
  await panel.getByRole('button', { name: 'Try again' }).click()
  await denied
  await expect(panel.getByRole('alert')).toContainText('Couldn’t verify')
  assert.deepEqual(requests.map(([url]) => url), ['/api/studio/apps', '/api/studio/apps'])
  buildRegistry = 'build'
  rowTarget = 'another-app'
  await panel.getByRole('button', { name: 'Try again' }).click()
  await expect(panel).toContainText('Could not verify')
  await expect(panel.getByRole('link')).toHaveCount(0)
  await expect(panel.getByText('Owner operations')).toHaveCount(0)
  assert.ok(!requests.some(([url]) => url.endsWith('/launch')))
  rowTarget = 'target'
  await panel.getByRole('button', { name: 'Try again' }).click()
  await expect(panel.getByRole('link', { name: 'Open build' })).toHaveAttribute('href', '/apps/my-app/building')
  await expect(panel.getByRole('button', { name: 'Start build' })).toHaveCount(0)
  await expect(panel.getByText('Owner operations')).toBeVisible()
  await panel.getByText('All versions (2)').click()
  await expect(panel.getByRole('link', { name: /Design · Version 1/ })).toHaveAttribute('href', '/apps/my-app/building?document=design%3F1')
  const download = page.waitForEvent('download')
  await panel.getByRole('button', { name: 'Download app bundle' }).click()
  assert.equal((await download).suggestedFilename(), 'target-bundle-4.zip')
  assert.deepEqual(requests.slice(-2), [
    ['/api/studio/apps/my-app/launch', 'Bearer fixture-owner'],
    ['/api/studio/apps/my-app/launch/bundle-4/download', 'Bearer fixture-owner'],
  ])
  await chat.click()
  run = { build_id: 'unprepared', active_chat_id: 'not-ready', phase: 'genesis', active_workflow_id: 'DesignDocs' }
  await project.click()
  await expect(panel.getByRole('link', { name: 'Open build' })).toHaveAttribute('href', '/apps/my-app/building')
  await expect(panel.getByRole('button', { name: 'Download app bundle' })).toBeVisible()
  await expect(panel.locator('a[href*="not-ready"]')).toHaveCount(0)
  assert.ok(!requests.some(([url]) => url.includes('recover-saved-app')))
  await chat.click()
  // An active import can have neither generated documents nor an accepted bundle.
  // Its source preparation route is still the only way to begin the build.
  imported = true
  run = null
  const noBundle = page.waitForResponse('**/api/studio/apps/my-app/launch')
  await project.click()
  await noBundle
  await expect(panel.getByText('No documents yet')).toBeVisible()
  await expect(panel.getByRole('link', { name: 'Open build' })).toHaveAttribute('href', '/apps/my-app/building')
  await expect(panel.getByRole('button', { name: 'Download app bundle' })).toHaveCount(0)
  assert.ok(!requests.some(([url]) => url.includes('recover-saved-app')))
  await chat.click()
  await expect(composer).toHaveValue('Follow-up draft')
  await expect(log.locator('.agent-message')).toHaveCount(1)
  await expect(workflow).toHaveCount(0)
  requests.length = 0
  await page.goto('https://studio.test/?restore=draft')
  const saved = page.getByText('Saved response', { exact: true })
  await expect(saved).toHaveCount(1)
  await page.reload()
  await expect(saved).toHaveCount(1)
  await expect(page.getByText('Oak', { exact: true })).toBeVisible()
  await expect(workflow).toHaveCount(0)
  assert.deepEqual(await page.evaluate(() => [!!window.lookedUp, !!window.delivered]), [false, false])
  assert.deepEqual(requests, [])

  await page.goto('https://studio.test/?restore=prior')
  await expect(workflow).toContainText('"existingChatId":"prior"')
  await page.reload()
  await expect(workflow).toContainText('"existingChatId":"prior"')
  const restored = JSON.parse(await workflow.innerText())
  assert.equal(restored.initialMessage, undefined)
  assert.equal(restored.freshSession, false)
  assert.equal(restored.mentions.messages[0].conversationId, 'prior')
  await page.getByRole('button', { name: 'New chat' }).click()
  await expect(composer).toBeEditable()
  await expect(saved).toHaveCount(0)
  assert.deepEqual(await page.evaluate(() => window.selection), { conversationId: null, adoptDraft: false })
  revoked = true
  await page.reload()
  await expect(page.getByRole('alert')).toContainText('Couldn’t reopen')
  await expect(workflow).toHaveCount(0)
  await expect(saved).toHaveCount(0)
  await expect(composer).toHaveCount(0)
  await page.getByRole('button', { name: 'New chat' }).click()
  await expect(composer).toBeEditable()
  await expect(saved).toHaveCount(0)
  assert.deepEqual(requests, Array.from({ length: 3 }, () =>
    ['/api/studio/apps/lesson-ledger/advisor/sessions', 'Bearer fixture-owner']))

  // A host restoring a saved conversation must not adopt a different tab-local review.
  requests.length = 0
  revoked = false
  await page.evaluate(() => sessionStorage.setItem(
    JSON.stringify(['overview-review', 'owner', 'studio', 'lesson-ledger', 'build']), 'current'))
  await page.goto('https://studio.test/?restore=prior&review')
  await expect(page.getByRole('button', { name: 'Review design' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'New chat' })).toBeDisabled()
  const pending = JSON.parse(await workflow.innerText())
  assert.equal(pending.existingChatId, 'prior')
  assert.equal(pending.mentions.messages[0].conversationId, 'prior')
  assert.equal(pending.inputBlocked, true)
  assert.deepEqual(requests, [
    ['/api/studio/apps/lesson-ledger/advisor/sessions', 'Bearer fixture-owner'],
    ['/api/studio/apps/lesson-ledger/advisor/prior/review', 'Bearer fixture-owner'],
  ])
  requests.length = 0
  await page.goto('https://studio.test/?restore=draft&review')
  await expect(saved).toHaveCount(1)
  await expect(workflow).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Review design' })).toHaveCount(0)
  assert.deepEqual(await page.evaluate(() => [!!window.lookedUp, !!window.delivered]), [false, false])
  assert.deepEqual(requests, [])
  assert.deepEqual(errors, [])
}

test('Overview waits for a verified receipt and never resubmits an ambiguous confirmation', async t => {
  const hook = path.join(pages, 'OverviewReview.jsx')
  const bundle = await build({
    stdin: { loader: 'jsx', resolveDir: shell, contents: [
      "import { createRoot } from 'react-dom/client'",
      'import { useOverviewReview } from ' + JSON.stringify(hook),
      'window.mozaiksAuth = { getAccessToken: () => "fixture-owner" }',
      'function View() {',
      '  const advisor = { appId: "host", projectRegistryId: "project", overviewReviews: true }',
      '  const review = useOverviewReview({ advisor, actorId: "owner", dashboardAppId: "one" })',
      '  return <><button onClick={() => review.select("advisor")}>Select</button>',
      '    <button disabled={review.awaiting} onClick={() => review.select(null)}>New chat</button>',
      '    <textarea disabled={review.blocked}/>{review.controls}</>',
      '}',
      'createRoot(document.getElementById("root")).render(<View />)',
    ].join('\n') },
    bundle: true, write: false, jsx: 'automatic', format: 'esm',
    nodePaths: [path.join(shell, 'node_modules')], alias: reactAlias,
  })
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  let ended = false
  let interruptedCancel
  const pathPrefix = '/api/studio/apps/one/advisor/advisor/review'
  const choice = { action_id: 'confirm_recommended_workflow', version: 'a'.repeat(64) }
  const requests = []
  await page.route('**/*', route => {
    const request = route.request()
    const pathname = new URL(request.url()).pathname
    if (pathname === '/') return route.fulfill({ contentType: 'text/html',
      body: '<div id="root"></div><script type="module" src="/entry.js"></script>' })
    if (pathname === '/entry.js') return route.fulfill({ contentType: 'text/javascript', body: bundle.outputFiles[0].text })
    requests.push([request.method(), pathname, request.headers().authorization, request.postDataJSON()])
    if (interruptedCancel && pathname === pathPrefix + '/cancel') {
      interruptedCancel.sent = true
      return route.abort('failed')
    }
    if (interruptedCancel && pathname === pathPrefix) {
      return route.fulfill({ json: interruptedCancel.sent ? interruptedCancel.after : {
        ...choice, state: 'pending', type: 'workflow_sequence', requires_confirmation: true,
        label: 'Review design', message: 'Review?',
      } })
    }
    if (ended && pathname === pathPrefix) return route.fulfill({ json: { state: 'closed' } })
    if (pathname === pathPrefix + '/cancel') return route.fulfill({ json: { state: 'idle' } })
    if (pathname === pathPrefix && requests.length > 4) return route.fulfill({ json: {
      ...choice, state: requests.length === 5 ? 'dismiss_only' : 'abortable',
    } })
    if (pathname === pathPrefix && requests.length === 1) return route.fulfill({ json: {
      ...choice, state: 'pending', type: 'workflow', requires_confirmation: true, label: 'Review design', message: 'Review?',
    } })
    if (pathname === pathPrefix + '/confirm') return route.abort('failed')
    if (pathname === pathPrefix + '/reconcile') return route.fulfill({ status: 409, json: {} })
    if (pathname === pathPrefix) return route.fulfill({ json: { ...choice, state: 'uncertain' } })
    return route.abort()
  })
  await page.goto('http://studio.test/')
  const button = name => page.getByRole('button', { name, exact: true })
  await button('Select').click()
  await button('Review design').click()
  await expect(page.getByRole('alert')).toBeVisible()
  await button('Check status').click()
  await expect(page.getByRole('alert')).toBeVisible()
  await button('Check status').click()
  await expect(page.getByText(/Workflow status unconfirmed/)).toBeVisible()
  await expect(button('New chat')).toBeDisabled()
  await expect(button('Resume workflow')).toHaveCount(0)
  await expect(button('Review design')).toHaveCount(0)
  await expect(page.getByRole('textbox')).toBeDisabled()
  assert.deepEqual(requests, [
    ['GET', pathPrefix, 'Bearer fixture-owner', null],
    ['POST', pathPrefix + '/confirm', 'Bearer fixture-owner', choice],
    ['POST', pathPrefix + '/reconcile', 'Bearer fixture-owner', choice],
    ['GET', pathPrefix, 'Bearer fixture-owner', null],
  ])
  for (const label of ['Dismiss review', 'Cancel before launch']) {
    await button('Select').click()
    await expect(button(label)).toBeVisible()
    await expect(button('Review design')).toHaveCount(0)
    await expect(page.getByRole('textbox')).toBeDisabled()
    await button(label).click()
    await expect(page.getByRole('textbox')).toBeEnabled()
    assert.deepEqual(requests.at(-1), ['POST', pathPrefix + '/cancel', 'Bearer fixture-owner', choice])
  }
  assert.equal(requests.filter(row => row[1].endsWith('/confirm')).length, 1)
  ended = true
  await page.reload()
  await expect(page.getByText(/This conversation has ended/)).toBeVisible()
  await expect(page.getByRole('textbox')).toBeDisabled()
  const count = requests.length
  await button('New chat').click()
  await expect(page.getByRole('textbox')).toBeEnabled()
  await page.reload()
  await expect(page.getByRole('textbox')).toBeEnabled()
  assert.equal(requests.length, count)

  // A lost cancellation can mean the decision is still pending, dismissed,
  // or already confirmed in another tab. Reading must never enter a workflow.
  for (const after of [{ state: 'idle' }, { state: 'check', ...choice },
    { state: 'pending', ...choice, type: 'workflow_sequence', requires_confirmation: true,
      label: 'Review design', message: 'Review?' }]) {
    interruptedCancel = { after, sent: false }
    await button('Select').click()
    await expect(button('Cancel')).toBeVisible()
    const first = requests.length
    await button('Cancel').click()
    await expect(page.getByRole('alert')).toBeVisible()
    await expect(button('New chat')).toBeDisabled()
    await button('Check status').click()
    await expect.poll(() => requests.slice(first)).toEqual([
      ['POST', pathPrefix + '/cancel', 'Bearer fixture-owner', choice],
      ['GET', pathPrefix, 'Bearer fixture-owner', null],
    ])
    await expect(page.getByRole('alert')).toHaveCount(0)
    await expect(button('Resume workflow')).toHaveCount(after.state === 'check' ? 1 : 0)
    await expect(button('Review design')).toHaveCount(after.state === 'pending' ? 1 : 0)
  }
})
