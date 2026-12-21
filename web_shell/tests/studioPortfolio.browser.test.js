import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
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
    plugins:[{name:'fixture-boundaries',setup(builder){
      builder.onResolve({filter:/^@mozaiks\/chat-ui\/workspace$|\/(useAppStudioData|useStudioSessionKey|useStudioAnalytics|useWorkspaceApps|useWorkspaceStudioData)\.js$/},args=>({path:args.path,namespace:'fixture'}));
      builder.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:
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
    const fixture={data:baseline,analytics:{registry,metrics:{mrr:available(0),active_users:{available:false,value:0}}},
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
      await expectSummary(page);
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
      await expectSummary(page);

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
        await expect(header.locator('img')).toHaveCount(0);
      }
      assert.deepEqual(externalImages,[]);
      branding=firstBrand;
      const beforeBridge=brandingReads.length;
      await page.evaluate(value=>window.replaceFixture(value),{...fixture,targetAppId:'factory-target',buildRegistryId:'registry-target'});
      await expect.poll(()=>page.evaluate(()=>window.studioSelection)).toEqual({appId:'factory-target',registryId:'registry-target'});
      assert.equal(await page.evaluate(()=>window.analyticsSelection),'first');
      await expect(page.getByRole('link',{name:'Open Project: Genesis Build · Theme Capture',exact:true})).toHaveAttribute('href','/apps/first/building');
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
