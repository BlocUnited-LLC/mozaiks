import assert from 'node:assert/strict';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ui = path.resolve(shell, '../chat-ui/src');
let browser;
let script;

before(async () => {
  const stubs = {
    ChatUIContext: `import {createContext,useContext} from 'react';
      export const ChatContext=createContext(null);export const useChatUI=()=>useContext(ChatContext);`,
    NavigationProvider: `import {createContext,useContext} from 'react';
      export const NavigationContext=createContext(null);export const useNavigation=()=>useContext(NavigationContext);`,
    componentRegistry: `import React from 'react';import {useLocation} from 'react-router-dom';
      function ProtectedPage(){
        const [draft,setDraft]=React.useState('');const location=useLocation();
        React.useEffect(()=>{window.mounts+=1;return()=>{window.unmounts+=1;};},[]);
        return <section><h1>Protected page</h1><input aria-label="Local draft" value={draft} onChange={event=>setDraft(event.target.value)}/><p data-query>{location.search}</p></section>;
      }
      const Login=()=> <h1>Sign in</h1>;
      export const hasComponent=()=>true;export const getComponent=name=>name==='Login'?Login:ProtectedPage;`,
    TransitionScreen: 'export const TransitionScreen=()=>null;',
    useTheme: 'export const useTheme=()=>({});',
    brandAssets: 'export const getChatBackgroundSrc=()=>null;',
    Header: 'export default ()=>null;', Footer: 'export default ()=>null;', MobileBottomBar: 'export default ()=>null;',
  };
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React,{useState} from 'react';import {createRoot} from 'react-dom/client';
      import {BrowserRouter,useNavigate} from 'react-router-dom';
      import RouteRenderer from ${JSON.stringify(path.join(ui, 'components/RouteRenderer.jsx'))};
      import {ChatContext} from ${JSON.stringify(path.join(ui, 'context/ChatUIContext'))};
      import {NavigationContext} from ${JSON.stringify(path.join(ui, 'providers/NavigationProvider'))};
      const route={path:'/apps/:appId/collaboration',component:'ProtectedPage',meta:{appShell:false,requiresAuth:true,requiresRole:'member',tag:'meta-a',routeAuth:{module:'access',action:'authorize',params:{app_id:'$route.appId',community_id:'$query.community',policy:'$query.policy',tag:'$meta.tag',hint:'$user.hint',literal:'fixed'}}}};
      window.mounts=0;window.unmounts=0;window.authorizations=[];
      // Deliberately ignore abort when replying: the wrapper must reject stale settlements itself.
      window.fetch=(url,options)=>new Promise(resolve=>{
        window.authorizations.push({url,body:JSON.parse(options.body),headers:options.headers,signal:options.signal,resolve});
      });
      window.reply=(index,body={allowed:true},status=200)=>window.authorizations[index].resolve({ok:status>=200&&status<300,json:async()=>body});
      window.mozaiksAuth={getAccessToken:()=> 'fixture-user-token'};
      const authProjection={required:true,runtime:{enabled:true,provider:'oidc',local_development:false},frontend:{authority:'https://issuer-a.test',discovery_url:'https://issuer-a.test/discovery',client_id:'client-a'}};
      function Fixture(){
        const [user,setUser]=useState({id:'owner',user_id:'owner',sub:'owner',iss:'issuer-a',app_id:'host-a',tenant_id:'tenant-a',workspace_id:'workspace-a',roles:['member'],scopes:['read'],hint:'user-a'});
        const [config,setConfig]=useState({appId:'host-a',app_id:'configured-alias-a',chat:{defaultAppId:'chat-a'},auth:authProjection});
        const [verifiedNavigation,setVerifiedNavigation]=useState({appId:'host-a',auth:authProjection});
        const [authLoading,setAuthLoading]=useState(false);const [authenticated,setAuthenticated]=useState(true);
        const [pages,setPages]=useState([route,{path:'/login',component:'Login',meta:{requiresAuth:false,appShell:false}}]);
        window.go=useNavigate();window.setPrincipal=update=>setUser(current=>({...current,...update}));
        window.setConfig=update=>setConfig(current=>({...current,...update}));
        window.setVerifiedNavigation=update=>setVerifiedNavigation(current=>({...current,...update}));
        window.patchBootstrap=update=>setVerifiedNavigation(current=>({...current,auth:{...current.auth,...update,
          runtime:{...current.auth?.runtime,...update.runtime},frontend:{...current.auth?.frontend,...update.frontend}}}));
        window.setAuthLoading=setAuthLoading;window.setAuthenticated=setAuthenticated;
        window.setRoute=update=>setPages(current=>[{...current[0],meta:{...current[0].meta,...update}},current[1]]);
        window.cloneRoutes=()=>setPages(current=>current.map(page=>({...page,meta:{...page.meta}})));
        window.cloneUser=()=>setUser(current=>({...current}));
        return <ChatContext.Provider value={{user,config,loading:authLoading}}><NavigationContext.Provider value={{pages,loading:false,navigation:verifiedNavigation,landing_spot:'/'}}>
          <RouteRenderer isAuthenticated={authenticated}/>
        </NavigationContext.Provider></ChatContext.Provider>;
      }
      createRoot(document.querySelector('main')).render(<BrowserRouter><Fixture/></BrowserRouter>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx' },
    alias: Object.fromEntries(['react', 'react-dom', 'react-router-dom'].map(name => [name, path.join(shell, 'node_modules', name)])),
    define: { 'process.env.NODE_ENV': '"production"', 'process.env': '{}', 'import.meta.env': '{}' },
    plugins: [{ name: 'route-host-boundaries', setup(builder) {
      builder.onResolve({ filter: /(?:ChatUIContext|NavigationProvider|componentRegistry|TransitionScreen|useTheme|brandAssets|layout\/(?:Header|Footer|MobileBottomBar))(?:\.[jt]sx?)?$/ }, args => ({ path: path.basename(args.path).replace(/\.[jt]sx?$/, ''), namespace: 'fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, args => ({ contents: stubs[args.path], loader: 'jsx', resolveDir: shell }));
    } }],
  });
  script = bundle.outputFiles[0].text;
  browser = await chromium.launch();
});
after(async () => browser?.close());

async function fixture(t, viewport = { width: 1280, height: 800 }) {
  const page = await browser.newPage({ viewport });
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.route('http://route.test/**', route => route.fulfill({ contentType: 'text/html', body: '<main></main>' }));
  await page.goto('http://route.test/apps/app-a/collaboration?community=community-a&room=one');
  await page.addScriptTag({ type: 'module', content: script });
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(1);
  return page;
}

async function allow(page, index) {
  await page.evaluate(index => window.reply(index), index);
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toBeVisible();
}

for (const width of [390, 1280]) {
  test(`irrelevant room queries preserve authorization, the mounted page and its draft (${width}px)`, async t => {
    const page = await fixture(t, { width, height: 800 });
    await allow(page, 0);
    await page.getByRole('textbox', { name: 'Local draft' }).fill('Keep my room draft');
    const mounted = await page.evaluate(() => ({ mounts: window.mounts, unmounts: window.unmounts }));
    for (const query of [
      '?community=community-a&room=two&thread=thread-b&tab=votes',
      '?tab=threads&community=community-a&room=three&returnTo=%2Fme',
      '?community=community-a&community=ignored&room=four#selected',
    ]) {
      await page.evaluate(query => window.go('/apps/app-a/collaboration' + query), query);
      await expect(page.locator('[data-query]')).toHaveText(query.split('#')[0]);
      await expect(page.getByRole('textbox', { name: 'Local draft' })).toHaveValue('Keep my room draft');
      assert.equal(await page.evaluate(() => window.authorizations.length), 1);
    }
    await page.evaluate(() => window.cloneRoutes());
    await expect(page.getByRole('textbox', { name: 'Local draft' })).toHaveValue('Keep my room draft');
    assert.equal(await page.evaluate(() => window.authorizations.length), 1);
    assert.deepEqual(await page.evaluate(() => ({ mounts: window.mounts, unmounts: window.unmounts })), mounted);
    assert.deepEqual(await page.evaluate(() => window.authorizations[0].body), {
      app_id: 'app-a', community_id: 'community-a', policy: '', tag: 'meta-a', hint: 'user-a', literal: 'fixed',
    });
  });
}

test('same-shaped trusted user replacement requires a fresh verdict before rendering', async t => {
  const page = await fixture(t);
  await allow(page, 0);
  const mounts = await page.evaluate(() => window.mounts);
  await page.evaluate(() => window.cloneUser());
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(2);
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);
  assert.equal(await page.evaluate(() => window.mounts), mounts);
  assert.deepEqual(await page.evaluate(() => window.authorizations[1].body), await page.evaluate(() => window.authorizations[0].body));
  await allow(page, 1);
});

test('verified auth bootstrap and independently configured app scopes invalidate the same principal', async t => {
  const page = await fixture(t);
  await allow(page, 0);
  const body = await page.evaluate(() => window.authorizations[0].body);
  const changes = [
    () => window.patchBootstrap({ frontend: { authority: 'https://issuer-b.test' } }),
    () => window.patchBootstrap({ frontend: { discovery_url: 'https://issuer-b.test/discovery' } }),
    () => window.patchBootstrap({ frontend: { client_id: 'client-b' } }),
    () => window.patchBootstrap({ required: false, runtime: { enabled: false, provider: 'none', local_development: true } }),
    () => window.patchBootstrap({ runtime: { local_development: false } }),
    () => window.setConfig({ chat: { defaultAppId: 'chat-b' } }),
    () => window.setConfig({ app_id: 'configured-alias-b' }),
    () => window.setConfig({ appId: 'configured-host-b' }),
    () => window.setVerifiedNavigation({ appId: 'navigation-host-b' }),
    () => {
      window.setVerifiedNavigation({ auth: null });
      window.setConfig({ auth: { required: true, runtime: { enabled: true, provider: 'oidc', local_development: false }, frontend: { authority: 'https://fallback-issuer.test', discovery_url: 'https://fallback-issuer.test/discovery', client_id: 'fallback-client' } } });
    },
  ];
  for (const [index, change] of changes.entries()) {
    const mounts = await page.evaluate(() => window.mounts);
    await page.evaluate(change);
    await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(index + 2);
    await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);
    assert.equal(await page.evaluate(() => window.mounts), mounts);
    assert.deepEqual(await page.evaluate(index => window.authorizations[index + 1].body, index), body);
    await allow(page, index + 1);
  }
});

test('every declared input and trusted identity change hides the child until its new verdict', async t => {
  const page = await fixture(t);
  assert.equal(await page.evaluate(() => window.mounts), 0, 'initial authorization cannot mount private content');
  await allow(page, 0);
  const changes = [
    () => window.go('?community=community-b&room=one'),
    () => window.go('?community=community-b&policy=policy-b'),
    () => window.go('/apps/app-b/collaboration?community=community-b&policy=policy-b'),
    () => window.go('/apps/app-b/collaboration/?community=community-b&policy=policy-b'),
    () => window.setRoute({ tag: 'meta-b' }),
    () => window.setPrincipal({ hint: 'user-b' }),
    () => window.setPrincipal({ id: 'new-owner' }),
    () => window.setPrincipal({ user_id: 'new-user-id' }),
    () => window.setPrincipal({ sub: 'new-subject' }),
    () => window.setPrincipal({ iss: 'issuer-b' }),
    () => window.setPrincipal({ app_id: 'host-b' }),
    () => window.setPrincipal({ tenant_id: 'tenant-b' }),
    () => window.setPrincipal({ workspace_id: 'workspace-b' }),
    () => window.setPrincipal({ roles: ['member', 'operator'] }),
    () => window.setPrincipal({ scopes: ['read', 'write'] }),
    () => window.setPrincipal({ is_admin: true }),
    () => window.setConfig({ appId: 'configured-host-b' }),
    () => window.setRoute({ requiresRole: 'operator' }),
    () => window.setRoute({ routeAuth: { module: 'other-access', action: 'authorize', params: { community_id: '$query.community' } } }),
    () => window.setRoute({ routeAuth: { module: 'other-access', action: 'check', params: { community_id: '$query.community' } } }),
    () => window.setRoute({ routeAuth: { module: 'other-access', action: 'check', params: { community_id: '$query.community', literal: 'changed' } } }),
  ];
  for (const [index, change] of changes.entries()) {
    const mounts = await page.evaluate(() => window.mounts);
    await page.evaluate(change);
    await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(index + 2);
    await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);
    assert.equal(await page.evaluate(() => window.mounts), mounts, 'new identity stays hidden while its answer is held');
    await allow(page, index + 1);
  }
});

test('aborted old allow and deny responses cannot replace the current verdict', async t => {
  const page = await fixture(t);
  await page.evaluate(() => window.go('?community=community-b'));
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(2);
  assert.equal(await page.evaluate(() => window.authorizations[0].signal.aborted), true);
  await page.evaluate(() => window.reply(1, { allowed: false, reason: 'Current community denied' }));
  await expect(page.getByText('Current community denied', { exact: true })).toBeVisible();
  await page.evaluate(() => window.reply(0));
  await expect(page.getByText('Current community denied', { exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);

  await page.evaluate(() => window.go('?community=community-c'));
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(3);
  await page.evaluate(() => window.go('?community=community-d'));
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(4);
  await allow(page, 3);
  const mounts = await page.evaluate(() => window.mounts);
  await page.evaluate(() => window.reply(2, { allowed: false, reason: 'Old denial' }));
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toBeVisible();
  assert.equal(await page.evaluate(() => window.mounts), mounts);
  await expect(page.getByText('Old denial', { exact: true })).toHaveCount(0);
});

test('auth loading, signed-out, role denial and malformed declarations do not mount the page', async t => {
  const page = await fixture(t);
  await allow(page, 0);
  await page.evaluate(() => window.setAuthLoading(true));
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);
  assert.equal(await page.evaluate(() => window.authorizations.length), 1);
  await page.evaluate(() => window.setAuthLoading(false));
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(2);
  await allow(page, 1);
  await page.evaluate(() => window.setPrincipal({ roles: ['visitor'] }));
  await expect(page.getByRole('heading', { name: 'Access denied', exact: true })).toBeVisible();
  assert.equal(await page.evaluate(() => window.authorizations.length), 2);
  await page.evaluate(() => window.setPrincipal({ roles: ['member'] }));
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(3);
  await allow(page, 2);
  await page.evaluate(() => window.setRoute({ routeAuth: { module: 'access', action: '' } }));
  await expect(page.getByText('Route authorization is not configured correctly.', { exact: true })).toBeVisible();
  assert.equal(await page.evaluate(() => window.authorizations.length), 3);
  await page.evaluate(() => window.setAuthenticated(false));
  await expect(page.getByRole('heading', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);
  await page.evaluate(() => {
    window.setPrincipal({ id: null, user_id: null, sub: null, roles: [], scopes: [] });
    window.mozaiksAuth.getAccessToken = () => null;
    window.setRoute({ requiresAuth: false, requiresRole: null, routeAuth: { module: 'access', action: 'authorize', params: {} } });
    window.go('/apps/app-a/collaboration');
  });
  await expect.poll(() => page.evaluate(() => window.authorizations.length)).toBe(4);
  await expect(page.getByRole('heading', { name: 'Protected page', exact: true })).toHaveCount(0);
  assert.equal(await page.evaluate(() => window.authorizations[3].headers.Authorization), undefined);
  await page.evaluate(() => window.reply(3, { allowed: false, reason: 'Visitors denied by the backend' }));
  await expect(page.getByText('Visitors denied by the backend', { exact: true })).toBeVisible();
});
